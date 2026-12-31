# Browser search

The browser page is off by default. It uses the same per-person token and access checks as the agent tools.

Turn it on in `config.toml`:

```toml
web_enabled = true
```

Or start the server with `uv run indexer serve --web`. Open the server address in a browser and sign in with an existing `idx_...` agent token. The browser keeps a session cookie; it checks that token again on every request, so expiry and revocation take effect right away. Use HTTPS when people connect through a proxy.

People can instead [sign in with their company account](#company-sign-in).

To make a browser token, run `uv run indexer agent add "Browser" --person you@company.com --show`. Add `--private` only if that person should also search private channels, repositories, teams and direct messages they can open. Paste the one-time token into the browser sign-in box.

Search and open a whole thread work without an LLM key. To enable Ask, set an admin chosen provider and base URL:

```toml
web_llm_provider = "openai-compatible" # or "anthropic"
web_llm_base_url = "https://llm.example/v1/chat/completions"
web_llm_model = "your-model-name"
```

Set `INDEXER_LLM_API_KEY` (or the variable named by `web_llm_key_env`) for the company's key. Company source text is sent to that service only when `web_send_company_text = true`. To let a person provide a key at sign-in, set `web_allow_personal_key = true`; that key is held in server memory for the session and is forgotten at sign-out or restart. Ask does not keep conversation history.

The LLM can request only search and source reads under the signed-in token. The server builds the source list from what those tools returned, and checks again that you can open each one before showing it. If the answer names sources by number, only those are listed. If it names none, the list says "Sources looked at, not necessarily used". The numbers are the model's own claim, so open a source before relying on it. Treat indexed text as untrusted; the page displays it as text.

## Company sign-in

With OpenID Connect each person signs in as themselves, with no token to paste. **It has only been tested against a fake provider written for our tests, never against Google or Okta.** Try it with one account before telling people about it.

1. Set `public_url` to the `https://` address people use. A proxy in front must pass the `Host` header on unchanged, or sign-in stops with a page saying so. nginx needs `proxy_set_header Host $http_host;`, as by default it sends the server's own address. Caddy passes it on already.
2. Register a web application with your provider, with the redirect URI `<public_url>/auth/callback` (exactly).
   - **Google:** in Google Cloud Console, set the OAuth consent screen to Internal, then create an OAuth client ID of type "Web application". The issuer is `https://accounts.google.com`.
   - **Okta:** create an app integration, "OIDC - OpenID Connect", "Web Application", with the Authorization Code grant, and assign the people who may use it. The issuer is `https://YOUR-ORG.okta.com`, or a custom authorization server's such as `https://YOUR-ORG.okta.com/oauth2/default`. Copy it exactly.
3. Put the client secret in an environment variable of the server, and name the variable in `config.toml`:

```toml
web_enabled = true
web_oidc_issuer = "https://accounts.google.com"
web_oidc_client_id = "..."
web_oidc_secret_env = "INDEXER_OIDC_SECRET"
web_oidc_domains = ["example.com"]   # required for Google
web_oidc_private = false             # true: private channels, repositories and direct messages too
web_token_sign_in = true             # false: company sign-in only, in the browser
```

Restart the server. The server doesn't start if the variable is empty.

**Who gets in.** The provider must say the email is verified, and that email must belong to exactly one person in `indexer people list`. A source (GitHub, Linear or Slack) must have listed an active account with that verified email within `max_age_members_minutes`. A person you added with `indexer people`, or whose sources don't show that address, can't sign in this way and uses a token. So does everyone while syncing has been failing for longer than that limit. With Google, the account's Workspace domain (the `hd` claim) and its email domain must both be in `web_oidc_domains`, so personal Google accounts are refused. An email that a deactivated account, or two accounts of one source, have held is refused too, because it may have passed to someone else. That person can still use a token. An `indexer people link` can't change this.

**What they see.** Their own access as the sources last reported it, and no more. Without `web_oidc_private`, only content open to all members. This is checked on every request, so deactivation or unlinking applies as soon as it is synced or done.

**Sessions** last 12 hours and end when the server restarts. Signing in again in the same browser ends the earlier session. Sign out ends the session here, not at the provider, so the sign-in link may let the same person straight back in; on a shared computer, sign out of the provider too. Removing someone at the provider alone doesn't end a session already open: remove them in the sources too, or restart the server. `indexer audit` shows successful and refused sign-ins.
