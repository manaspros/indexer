"""Import a standard Slack export (zip or unpacked folder), to have history without days of API calls.

An export says who could read a channel when it was made, not who can today:
- With a connected SlackConnector, only channels the bot is in now are imported, with today's readers.
  sync() then re-reads them through the API, which removes what was edited or deleted since the export.
- Without one, private channels and direct messages stay hidden (complete=False) until access() has read
  their members. Public channels carry the export's date, so the store hides them once that is too old.
"""
from __future__ import annotations

import json
import re
import zipfile
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..models import Acl, Container, SyncBatch
from ..ports import Unfinished
from .slack import (
    Json,
    SlackConnector,
    channel_id,
    channel_kind,
    display_name,
    is_full_member,
    make_item,
    principal,
    user_id,
)

# File in the export -> what its channels are. groups, mpims and dms exist only in fuller exports.
LISTS = {"channels.json": {"is_private": False}, "groups.json": {"is_private": True},
         "mpims.json": {"is_private": True, "is_mpim": True}, "dms.json": {"is_private": True, "is_im": True}}
BATCH = 500


class SlackExport:
    """`exported_at` is needed for an unpacked folder, whose file dates say nothing reliable."""

    def __init__(self, path: str | Path, *, live: SlackConnector | None = None,
                 exported_at: datetime | None = None, base_url: str | None = None):
        self._path, self._live = Path(path), live
        self._zip = None if self._path.is_dir() else zipfile.ZipFile(self._path)
        self._names = self._list_files()
        if exported_at is None:
            if self._zip is None:
                raise ValueError("exported_at is required for an unpacked export")
            # Zip entries carry no time zone. Reading them as UTC can be hours off, so callers who know
            # the exact time should pass it.
            exported_at = max(datetime(*i.date_time, tzinfo=UTC) for i in self._zip.infolist())
        self.exported_at = min(exported_at, datetime.now(UTC))
        self._base_url = base_url
        self.skipped_channels: list[str] = []       # the bot is not in these today
        self.skipped_messages = 0                   # entries that are not valid messages

    def batches(self) -> Iterator[SyncBatch]:
        users: dict[str, Json] = {u["id"]: u for u in self._json("users.json") or []}
        base_url, current = self._base_url, None
        unfinished = None
        if self._live:
            try:
                yield from self._live.access(sweep=False)
            except Unfinished as e:     # such as one channel's member list. Nobody can read that channel.
                unfinished = e
            base_url = self._live.base_url
            current = self._live.current_channels()
        else:
            # The export does not name its workspace. Most of its users belong to it.
            teams = Counter(u.get("team_id") for u in users.values() if u.get("team_id"))
            team = teams.most_common(1)[0][0] if teams else ""
            yield SyncBatch("slack", self.exported_at,
                            principals=[principal(u, team) for u in users.values()])

        def name(user: str) -> str:
            return self._live.user_name(user) if self._live else display_name(users.get(user, {"id": user}))

        for file, kind in LISTS.items():
            for channel in self._json(file) or []:
                cid = channel["id"]
                if current is not None and cid not in current:
                    self.skipped_channels.append(cid)
                    continue
                if current is None:
                    yield SyncBatch("slack", self.exported_at, containers=[
                        self._container(channel | kind, users, team, name, base_url)])
                folder = cid if kind.get("is_im") else channel["name"]
                yield from self._messages(cid, folder, name, base_url)
        if unfinished:
            raise unfinished

    def _container(self, channel: Json, users: dict[str, Json], team: str, name: Any,
                   base_url: str | None) -> Container:
        cid = channel["id"]
        if channel["is_private"]:
            acl = Acl("restricted", frozenset(), self.exported_at, complete=False)
        else:
            guests = {m for m in channel.get("members") or [] if not is_full_member(users.get(m, {}), team)}
            acl = Acl("members", frozenset(map(user_id, guests)), self.exported_at)
        if channel.get("is_im"):
            title = "Direct message: " + ", ".join(name(m) for m in channel.get("members") or [])
        else:
            title = f"#{channel['name']}"
        return Container(channel_id(cid), "slack", channel_kind(channel), title, acl,
                         f"{base_url}archives/{cid}" if base_url else None)

    def _messages(self, channel: str, folder: str, name: Any, base_url: str | None) -> Iterator[SyncBatch]:
        items = []
        # Newest day first, as in sync(), so recent history is searchable soonest.
        for file in sorted(self._days(folder), reverse=True):
            for message in self._json(file) or []:
                try:
                    item = make_item(channel, message, name, base_url)
                except (AttributeError, KeyError, TypeError, ValueError):
                    self.skipped_messages += 1
                    continue
                if item:
                    items.append(item)
            if len(items) >= BATCH:
                yield SyncBatch("slack", self.exported_at, items=items)
                items = []
        if items:
            yield SyncBatch("slack", self.exported_at, items=items)

    # Files. Everything is read in place: nothing is unpacked, so names in the zip cannot escape a folder.

    def _list_files(self) -> set[str]:
        if self._zip:
            return set(self._zip.namelist())
        return {p.relative_to(self._path).as_posix() for p in self._path.rglob("*.json")}

    def _days(self, folder: str) -> list[str]:
        day = re.compile(re.escape(folder) + r"/\d{4}-\d{2}-\d{2}\.json")
        return [n for n in self._names if day.fullmatch(n)]

    def _json(self, name: str) -> Any:
        if name not in self._names:
            return None
        raw = self._zip.read(name) if self._zip else (self._path / name).read_bytes()
        return json.loads(raw)
