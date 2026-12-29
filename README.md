<picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-dark.svg"><img src="docs/assets/hero-light.svg" width="100%" alt="indexer: company context for AI agents. Each agent finds what its person can open, and nothing else. Asha and Ben ask why the billing cutover moved. Asha, who is in the private leads channel, gets two messages. Ben gets one, and his agent isn't told that anything was left out."></picture>

<p align="center">
  <a href="#try-it-in-one-line"><b>Try it</b></a> &nbsp;·&nbsp;
  <a href="docs/setup/getting-started.md">Connect your sources</a> &nbsp;·&nbsp;
  <a href="#why-you-can-check-the-claim">Tests</a> &nbsp;·&nbsp;
  <a href="#does-it-give-better-answers">Benchmark</a> &nbsp;·&nbsp;
  <a href="#compared-with">Compare</a> &nbsp;·&nbsp;
  <a href="docs/STATUS.md">Status</a>
</p>

<p align="center">
  <a href="https://github.com/manaspros/indexer/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/manaspros/indexer/actions/workflows/tests.yml/badge.svg?branch=main"></a>
</p>

**indexer is an open-source, self-hosted search layer over Slack, GitHub and Linear for AI agents.** It works with Claude Code and other [MCP](https://modelcontextprotocol.io) clients.

Your agent is only as good as what it knows about your company. But give it one shared key to everything, and anyone who can ask it a question can reach the private channels too. indexer gives each agent the view of the person it works for.

> [!WARNING]
> **Early version.** It has only been tested against fake Slack, GitHub and Linear servers, never a live workspace. Start with a test organisation.

## Try it in one line

No accounts and no tokens. You need [uv](https://docs.astral.sh/uv/) and git.

```sh
uvx --from git+https://github.com/manaspros/indexer indexer demo
```

```text
Question: Why did the billing cutover move?

Asha's agent gets 2 results:
  billing    The billing cutover moved from 30 September to 15 November.
  leads      Billing cutover: we move it because the Acme contract is not signed.

Ben's agent gets 1 result:
  billing    The billing cutover moved from 30 September to 15 November.
```

The company is invented. The store, the access check, the search and the MCP server are the real ones.

## What you get

<table>
  <tr>
    <td width="50%" valign="top"><b>Access follows the person</b><br>Every call checks what this person can open, from reader lists copied about every 15 minutes. Hidden and nonexistent items get the same reply.</td>
    <td width="50%" valign="top"><b>Not sure means no</b><br>If the server can't tell who may read something, nobody can. Reader lists that get too old stop working.</td>
  </tr>
  <tr>
    <td valign="top"><b>Evidence, not answers</b><br>Agents get passages with author, date and link, so a person can check them at the source.</td>
    <td valign="top"><b>Threads and history</b><br>An agent can open a whole thread, and is told when a newer item says it replaces an old one.</td>
  </tr>
  <tr>
    <td valign="top"><b>Nothing to run beside it</b><br>One Python program and one SQLite file. No separate database, no vector service, no GPU.</td>
    <td valign="top"><b>No AI bill for searching</b><br>With the default settings, search calls no AI model. You pay only for the agent you already use.</td>
  </tr>
</table>

## How it works

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/flow-dark.svg"><img src="docs/assets/flow-light.svg" width="100%" alt="Slack, GitHub and Linear are copied into one SQLite file with the text, who can read it, and the search index. Every call checks what this person can open, before ranking. The agent gets passages with author, date and link over MCP."></picture>

Agents get two read-only tools: `search_context` and `read_source`. [What they return](docs/tools.md).

## Why you can check the claim

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/proof-dark.svg"><img src="docs/assets/proof-light.svg" width="100%" alt="We tried to make it leak. 531 source scenarios, 10,425 access questions asked twice, and 1,855 automatic tests in all. No leak found. The sources were fake servers; a live workspace is the next test."></picture>

| Leak test, 27 December 2026 | Result |
|---|---|
| 531 scenarios: people removed, messages deleted, and requests to Slack, GitHub or Linear that keep failing | No leak found |
| Invented company with 80 people and 15,000 records: 10,425 questions in process, and again over HTTP | No leak found |
| Invented company with 200 people and 100,000 records | **Not finished:** 2 of 10 categories done |

"No leak found" isn't "leak-free". At 15,000 records, the 95% upper limit on the leak rate is 0.4% to 3.6%, depending on the category.

<details>
<summary><b>The access rule, and what it can't do</b></summary>

<br>

> A person, or an agent acting for them, gets only what that person can open in the original tool. That covers the text and any sign that hidden information exists.

- Access is checked on every call. Hidden and nonexistent items get the same reply.
- Ranking uses word statistics from readable text only, so hidden text can't shift the results.
- If the server can't tell who may read something, nobody can.
- An agent's own limits can only narrow what its person sees.

**What it can't do**

- **Changes take time to arrive.** Someone who loses access in Slack can keep it here until the next copy of the reader lists: normally up to 15 minutes, longer if syncing fails. Private content is hidden once its list is over 1 hour old, and content open to all members after 24 hours.
- **Some deletions can go unnoticed for a while**, if the source refuses to say what was deleted. Only people who can still open that channel, repository or team can read it.
- **Whoever runs the server can read the whole index.** It isn't encrypted by this program, so use disk encryption.
- **Prompt injection isn't solved.** Results are marked as untrusted, but a document can still try to mislead your agent.
- **It controls what it returns, not what happens next.** Text already in an agent's conversation or memory stays there after someone loses access, and an agent with web access could pass it on.
- **It copies the source's access as it is.** If something private sits in a public channel, everyone who can open that channel can find it here too.

The full rule, with its reasons, is in [Access scopes](docs/research/10-access-scopes.md).

</details>

## Does it give better answers?

<picture><source media="(prefers-color-scheme: dark)" srcset="docs/assets/answers-dark.svg"><img src="docs/assets/answers-light.svg" width="100%" alt="Answer score out of 100 on the same 150 questions: first version 62.1, after our reviews 62.1, with 20 results per search 71.6. The gain is 9.4 points, likely between 3 and 16. We tuned on these questions, so 430 unopened ones must still confirm it."></picture>

We read all 62 answers that lost points. Two thirds of the loss came from documents that no search had shown, so searches now return 20 results with shorter passages, instead of 10. An answer still costs about 1 cent with Claude Haiku 5.5 at list prices.

<details>
<summary><b>The numbers, what didn't work, and the limits</b></summary>

<br>

| Version | Answer score | Needed documents shown to the agent |
|---|---:|---:|
| Before our reviews | 62.1 | 80.7% |
| After them (`bench-candidate-2`) | 62.1 | 80.5% |
| The same, with the optional local reranker | 65.3 | 84.5% |
| **20 results per search (`bench-candidate-3`)** | **71.6** | **88.3%** |
| The same, with Claude Sonnet 5.6 answering | 91.3 | 97.7% |

- **20 results:** +9.4 points against `bench-candidate-2` (95% interval +2.9 to +16.1). It tests the longer list, the shorter passages and new wording for the agent together.
- **A stronger agent:** Claude Sonnet 5.6 scored 19.7 points more than Haiku 5.5 with the same search (+13.2 to +26.5), at about 15 cents per answer instead of 1. That is the model's gain, not ours. Sonnet was also the judge. Opus 5.6 checked 30 of its verdicts and agreed on 29.
- **Access:** no leak in 148 cases with people who could open 1% to 100% of the documents. When a needed document was hidden, 25 of 28 answers said something was missing, but so did 58 of 120 answers with nothing hidden.
- **Reranker:** +3.2 (-4.0 to +10.4), so no clear gain, and about 10 seconds more per question on a laptop. It's off by default.
- **Our reviews:** no change in answers. They fixed access and reliability problems.

Except where the table says otherwise, Claude Haiku 5.5 answered. The questions are about a company with 14,818 documents, a small part of [EnterpriseSaga](https://arxiv.org/abs/2612.25235). Claude Sonnet 5.6 judged the answers. Outside the access test, everyone could read everything. We chose settings on these same questions, so the gain may be flattered. **Don't compare the score with published ones.** The dataset states no licence, so only our measurements are here, not its text.

[Results](docs/benchmarks/results/), [why answers failed](docs/benchmarks/results/2026-12-27-saga-failures.md), [how to run it](docs/benchmarks/README.md).

</details>

## Connect your own sources

You need Python 3.12 or later.

```sh
git clone https://github.com/manaspros/indexer
cd indexer
uv sync
uv run indexer init --name "Your Name" --email you@company.com
uv run indexer connect github --include your-org/your-repo
uv run indexer sync
uv run indexer agent add "Claude Code" --person you@company.com --private
```

The last command prints what to paste into your MCP client. `--private` lets the agent use the private places that you can open yourself.

| Read next | |
|---|---|
| [Getting started](docs/setup/getting-started.md) | All steps, with the checks after each one |
| [GitHub](docs/setup/github.md), [Linear](docs/setup/linear.md), [Slack](docs/setup/slack.md) | Making the token, and what is copied. Slack has open questions about its terms |
| [Share it with a team](docs/setup/team.md) | One server for several people |
| [Search in a browser](docs/setup/web.md) | Optional browser page for people |
| [Commands](docs/commands.md), [settings](docs/setup/settings.md) | Reference |

## Compared with

All three of these connect to many more sources and are further along. Checked on 27 December 2026 from their documentation, not by running them.

| | Choose it for | Copying permissions from the source |
|---|---|---|
| **indexer** | A small tool to read, run and test: three sources, one file | Included, Apache 2.0 |
| [Onyx](https://github.com/onyx-dot-app/onyx) | Chat, search and agents for a whole company | [Onyx Cloud or Enterprise Edition](https://docs.onyx.app/admins/connectors/overview) |
| [PipesHub](https://github.com/pipeshub-ai/pipeshub-ai) | A context layer plus enterprise search | Listed under its [Business licence](https://github.com/pipeshub-ai/pipeshub-ai#business-and-enterprise-edition) |
| [Omni](https://github.com/getomnico/omni) | An AI agent for company data, on Postgres | [Permissions on each document](https://docs.getomni.co/user-guide/access-control), Apache 2.0 |

## What's next

- [ ] Run each connector against a real test workspace
- [ ] Measure answers for people who can read only part of the content
- [ ] Confirm the gain once, on 430 questions we haven't opened
- [ ] More sources

## Contribute

**The most useful thing you can do is try a connector on a test workspace and [tell us what broke](https://github.com/manaspros/indexer/issues).** Please don't put tokens or company text in an issue.

```sh
uv run pytest -q
uv run ruff check .
```

The tests need no network or accounts. [GOAL.md](GOAL.md) has the design decisions, and [docs/research](docs/research) the evidence behind them.

## Licence

[Apache 2.0](LICENSE). The pictures use the [Archivo](docs/assets/Archivo-OFL.txt) font, under the SIL Open Font License.
