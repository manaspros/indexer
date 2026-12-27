# Connect GitHub

> Tested only against a fake GitHub API. If something differs on the real one, please report it.

## Make a token

Create a [fine-grained personal access token](https://github.com/settings/personal-access-tokens) for the organisation, limited to the repositories you want to index.

| Permission | Access |
|---|---|
| Repository: Metadata, Contents, Issues, Pull requests | Read |
| Organisation: Members | Read |

**The token's owner needs write access to each repository.** GitHub shows a repository's list of collaborators only to people who can write to it. Without that list we can't tell who may read the repository, so it stays hidden from everyone.

## Connect it

```sh
uv run indexer connect github --include your-org/your-repo
```

Repeat `--include` for more repositories, or give only `your-org` for all of them. Without it, everything the token can see is indexed.

## What gets indexed

Issues, pull requests, reviews and comments, `CODEOWNERS`, and documentation files anywhere in the repository: `.md`, `.mdx`, `.markdown`, `.rst`, `.txt`, `.adoc` and READMEs, up to 1 MB each. No code.

Left out: everything in `node_modules`, `vendor` and `third_party`. In `bower_components`, `third-party`, `site-packages`, `.venv`, `venv`, `dist`, `build` and `target`, only READMEs and files in a documentation folder (`doc`, `docs`, `documentation`) are read. Outside documentation folders, `requirements*.txt`, `constraints*.txt` and `CMakeLists.txt` are left out.

## Who can read what

- **Private and internal repositories:** the people in GitHub's collaborator list, which includes teams and organisation owners. GitHub may let more people open an internal repository than it lists. They get nothing here.
- **Public repositories:** every member of the organisation, plus collaborators.

## Matching people

GitHub reports a usable email only for addresses on a domain your organisation has verified. For everyone else, link the account yourself:

```sh
uv run indexer people link person@company.com github:user:12345
```

The number is the `id` shown at `https://api.github.com/users/THEIR-LOGIN`. Check that it's the right person: this link gives them everything that account can read.

## How many repositories

Measured against a fake GitHub with very small repositories, never the real one:

| Repositories | Counted requests an hour, 5% changing | GitHub's hourly limit |
|---|---|---|
| 200 | about 600 REST and 270 GraphQL | 5,000 for a personal token |
| 1,000 | about 2,900 REST and 1,330 GraphQL | 5,000 for a personal token |

Busy repositories cost more, and so does the first sync after a restart. Near 1,000 repositories GitHub may
also slow you down through its separate limit per minute, so set `content_minutes` to 15 or more, or index fewer
repositories with `--include`.

## When GitHub partly fails

A repository that can't be read is skipped, retried and named by `indexer status`. If GitHub limits three lists of readers in a row, the round stops there. Each round takes the repositories in random order, so the same ones aren't left out every time. While GitHub tells us to wait, things deleted there can stay readable until the wait ends, which can be hours, but only to people who can still open the repository. If GitHub keeps refusing the
details of one repository while everything else works, things deleted there stay readable until it answers again,
but only to people who can still open that repository. Anyone removed from it still loses access on time.
