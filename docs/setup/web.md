# Browser search

The browser page is off by default. It uses the same per-person token and access checks as the agent tools.

Turn it on in `config.toml`:

```toml
web_enabled = true
```

Or start the server with `uv run indexer serve --web`. Open the server address in a browser and sign in with an existing `idx_...` agent token. The browser keeps a session cookie; it checks that token again on every request, so expiry and revocation take effect right away. Use HTTPS when people connect through a proxy.

To make a browser token, run `uv run indexer agent add "Browser" --person you@company.com --show`. Add `--private` only if that person should also search private channels, repositories, teams and direct messages they can open. Paste the one-time token into the browser sign-in box.

Search and open a whole thread work without an LLM key. To enable Ask, set an admin chosen provider and base URL:

```toml
web_llm_provider = "openai-compatible" # or "anthropic"
web_llm_base_url = "https://llm.example/v1/chat/completions"
web_llm_model = "your-model-name"
```

Set `INDEXER_LLM_API_KEY` (or the variable named by `web_llm_key_env`) for the company's key. Company source text is sent to that service only when `web_send_company_text = true`. To let a person provide a key at sign-in, set `web_allow_personal_key = true`; that key is held in server memory for the session and is forgotten at sign-out or restart. Ask does not keep conversation history.

The LLM can request only search and source reads under the signed-in token. The server builds the source list from what those tools returned, and checks again that you can open each one before showing it. If the answer names sources by number, only those are listed. If it names none, the list says "Sources looked at, not necessarily used". The numbers are the model's own claim, so open a source before relying on it. Treat indexed text as untrusted; the page displays it as text.
