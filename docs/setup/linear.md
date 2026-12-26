# Connect Linear

> Tested only against a fake Linear API. If something differs on the real one, please report it.

## Make a key

In Linear, open **Settings → Security & access → Personal API keys** and create a read-only key. The key sees what its owner sees, so its owner must be a member of every team you want to index, including private ones.

```sh
uv run indexer connect linear
```

## Who can read what

- **Public teams:** every member of the workspace, plus that team's guests.
- **Private teams:** their members only.
- **An issue shared with someone outside its team:** the team plus that person.
- **Projects:** anyone in one of the project's teams.

Your Linear email is matched automatically, because Linear confirms it when you sign in.

## Not indexed

Uploaded files, personal documents, and the history of projects. Linear lets anyone in the workspace open an uploaded file, even one in a private team, so it has no reader list we could follow.
