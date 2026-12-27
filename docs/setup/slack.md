# Connect Slack

> **Nothing here has run against a live Slack workspace.** It was tested only against a fake Slack API.

## Read this first: Slack's terms

We read Slack's public terms on 2026-12-26. This is an engineer's reading, not legal advice.

- **Use an app you create in your own workspace.** That's what the steps below do. Slack treats it as an internal app with normal rate limits. A shared app distributed by us would be limited to about 1 request a minute.
- **It is open whether Slack's rules on commercial distribution cover this project.** They mention "application templates" and free apps connected to a paid product. Ask Slack if your use is commercial.
- **Slack requires strong encryption of stored data, and deletion when you disconnect.** This program doesn't encrypt its index, so full-disk encryption is required. `indexer disconnect slack` deletes the data.
- Your own contract with Slack may say something different.

Details and sources: [04-connectors-permissions.md](../research/04-connectors-permissions.md).

## Make the app

1. Open [api.slack.com/apps](https://api.slack.com/apps) and choose **Create New App → From a manifest**.
2. Paste [slack_manifest.json](../../src/indexer/connectors/slack_manifest.json) and create the app.
3. Choose **Install to Workspace**. An administrator may need to approve it.
4. Under **OAuth & Permissions**, copy the **Bot User OAuth Token** (`xoxb-...`).
5. For events as they happen, open **Basic Information → App-Level Tokens** and create one with the `connections:write` scope (`xapp-...`). Without it, changes arrive when we next poll.

```sh
uv run indexer connect slack --app-token     # asks for both tokens
```

Leave out `--app-token` if you skipped step 5.

`connect` checks the bot token's permissions and names any that are missing. Without `users:read.email` it connects and warns: nobody is then matched by email. If Slack doesn't list the token's permissions and the app isn't in a channel yet, it can't check reading history and says so. Invite the app, then run `connect` again. The app-level token isn't checked.

## Choose the channels

The app reads only channels it's invited to. In each one, type `/invite @Context Indexer`.

**Inviting it to a private channel copies that channel into the index.** Its members can then search it here, and whoever runs the server can read it.

## Who can read what

- **Public channels:** all full members of the workspace, plus guests who are in the channel.
- **Private channels:** their members only.
- **Direct messages:** never indexed unless you connect with `--direct-messages` and add the `im:history`, `im:read`, `mpim:history` and `mpim:read` scopes to the app.

A message that mentions a channel you can't open shows a neutral label in place of the channel's name.

## A faster first import

Slack allows few requests a minute, so a large workspace can take days. You can load an export first. After `connect`:

```sh
uv run indexer import-slack slack-export.zip
uv run indexer sync slack
```

Only channels the app is in now are imported, with today's members.
