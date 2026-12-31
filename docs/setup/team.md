# Share one server between people

Run the server on one machine and give each person's agent its own token. The token decides whose access applies.

## On the server

First follow steps 1 and 2 of the [getting started guide](getting-started.md) to connect and sync your sources. Then:

```sh
uv run indexer people add "Asha Rao" asha@company.com
uv run indexer agent add "Asha's Claude Code" --person asha@company.com --show
uv run indexer serve
```

By default the agent can't use private channels, repositories or teams. Add `--private` to `agent add` to allow the ones that person can open.

To use another port, set `port` in `config.toml`, so that the address printed for clients is right too.

`--show` prints the token once and doesn't keep it. Send it to that person privately. The server stores only a hash, so a lost token can't be recovered: revoke it and add a new agent.

People who only use agents need no account on the server machine. Anyone who can read the server's files can read the whole index, so limit who can log in to it.

## HTTPS

The server listens on `127.0.0.1:8765`, which only the same machine can reach. To let others in, put a proxy that handles HTTPS in front, such as Caddy or nginx, and add its address to `config.toml`:

```toml
public_url = "https://context.company.com"
```

The proxy must pass on the original `Host` header, or every request gets error 421. Caddy does this by default. In nginx, add `proxy_set_header Host $host;`.

Run the proxy on the same machine if you can. If it's on another one, also set `host = "0.0.0.0"`. The part between the proxy and this server is then plain HTTP, and tokens and results cross it unprotected, so use a private link such as a VPN. The server can't check that for you. It only refuses to start if `public_url` isn't an `https://` address.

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
