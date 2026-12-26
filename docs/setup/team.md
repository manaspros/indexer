# Share one server between people

Run the server on one machine and give each person's agent its own token. The token decides whose access applies.

## On the server

```sh
uv run indexer people add "Asha Rao" asha@company.com
uv run indexer agent add "Asha's Claude Code" --person asha@company.com --show
uv run indexer serve
```

`--show` prints the token once and doesn't keep it. Send it to that person privately. The server stores only a hash, so a lost token can't be recovered: revoke it and add a new agent.

People who only use agents need no account on the server machine. Anyone who can read the server's files can read the whole index, so limit who can log in to it.

## HTTPS

The server listens on `127.0.0.1:8765`, which only the same machine can reach. To let others in, put a proxy that handles HTTPS in front, such as Caddy or nginx, and add its address to `config.toml`:

```toml
public_url = "https://context.company.com"
```

If the proxy is on another machine, also set `host = "0.0.0.0"`. The server refuses to start that way without an `https://` address, because tokens would cross the network unprotected.

## In each person's client

```sh
claude mcp add --transport http company-context https://context.company.com/mcp --header "Authorization: Bearer idx_..."
```

Tokens are checked on every request. The server doesn't offer an OAuth login, so clients that can't send a fixed header can't connect to it.

## Managing agents

```sh
uv run indexer agent list
uv run indexer agent revoke agent_1234abcd
```

A token lasts 90 days unless you set `--days` (at most 365).
