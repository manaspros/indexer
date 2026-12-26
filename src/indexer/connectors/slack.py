"""Slack, through an app the customer creates in their own workspace from slack_manifest.json.

The bot token reads only the channels the bot was invited to. Events (listen) are the fast path and only
ever carry hints: for anything about access, the current state is read back from Slack. Polling (sync)
and access() repair whatever an event missed. sync() never stops re-reading history: after the first pass
it starts over, newest first, which is how lost edits and deletions of old messages are found.

Channel mentions are stored as "<#C123>", never with a name. Call show_channels() before showing text.

Live search, designed but not built (Slack's Real-time Search API, assistant.search.context):
- For companies that may not, or do not want to, copy Slack. It replaces the index for source "slack".
- Each person connects Slack with OAuth and gets a user token (search:read.public, and .private if they
  choose). A bot token will not do: it needs an action_token from a Slack event. Guests cannot use it.
- Slack enforces that person's access. The agent's grant still applies on top: send only the channel_types
  the grant allows, and drop every result whose channel the grant or an admin rule excludes.
- A LiveSearcher sits beside ports.Searcher and returns full results (text, author, permalink), not chunk
  ids, because nothing may be written to the store. Slack forbids storing or copying what it returns.
- So: results live in the memory of one request. No index, embeddings, cache, saved session, summaries,
  claims, eval sets or logs of the text. Logs keep only counts and timing. read_source for a live result
  calls conversations.replies again with the user's token.
- Live results are not mixed into BM25 scores. They go in their own list, in Slack's order. Only a local
  reranker may see them, since a hosted one is a further copy.
- Limits: about 10 requests a minute per user and 20 results per page, so one search per agent call,
  no background use, and "Slack search is busy" when limited, which reveals nothing about content.
- A revoked or missing token means Slack is unavailable for that person. Never fall back to the bot token.
"""
from __future__ import annotations

import html
import json
import re
import textwrap
import threading
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as websocket_connect

from ..models import Acl, Container, Item, Principal, Scan, SyncBatch
from .http import Api, HttpError, RateLimited

Json = dict[str, Any]

HIDDEN_CHANNEL = "[a channel not shown here]"
CONTENT_SUBTYPES = {None, "bot_message", "me_message", "file_share", "thread_broadcast",
                    "assistant_app_thread", "document_mention"}

POLL_WINDOW = timedelta(days=2)
SWEEP_WINDOW = timedelta(days=30)
REREAD_EVERY = timedelta(hours=24)
RELIST_AFTER = timedelta(minutes=5)

# Requests a minute, from each method's reference page. Slack's terms forbid exceeding them on purpose.
LIMITS = {"users.list": 20, "conversations.members": 100, "users.info": 100, "conversations.history": 50,
          "conversations.replies": 50, "conversations.info": 50, "users.conversations": 50}
TEMPORARY = {"internal_error", "fatal_error", "service_unavailable", "request_timeout", "ratelimited",
             "fetch_members_failed", "team_added_to_org", "external_channel_migrating"}


# --- Text ---------------------------------------------------------------------------------------------

_TOKEN = re.compile(r"<([^<>\n]+)>")
_CHANNEL_REF = re.compile(r"<#([A-Z0-9]+)>")
_FENCE = re.compile(r"```(.*?)```", re.DOTALL)
_PERMALINK = re.compile(r"(https://[\w.-]+\.slack\.com/archives/[A-Z0-9]+/p\d+)\?[^\s<>|)]*")


def show_channels(text: str, names: Mapping[str, str]) -> str:
    """Fill in channel names for one reader. `names` maps the container ids they may see to names."""
    return _CHANNEL_REF.sub(lambda m: names.get(channel_id(m[1]), HIDDEN_CHANNEL), text)


def plain_text(text: str, user_name: Callable[[str], str]) -> str:
    """Slack markup as readable text. Channel mentions stay as raw references, without their names."""
    parts = _FENCE.split(text)
    for i, part in enumerate(parts):
        code = i % 2 == 1
        part = _TOKEN.sub(lambda m, code=code: _token(m[1], user_name, code), part)
        part = html.unescape(part)
        parts[i] = f"\n```\n{part.strip(chr(10))}\n```\n" if code else part
    return re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()


def _token(inner: str, user_name: Callable[[str], str], code: bool) -> str:
    target, _, label = inner.partition("|")
    if target.startswith("#"):
        return f"<{target}>"
    if target.startswith("@"):
        return "@" + user_name(target[1:])
    if target.startswith("!"):
        if target in ("!here", "!channel", "!everyone"):
            return "@" + target[1:]
        return label or ("@user-group" if target.startswith("!subteam") else "")
    if target.startswith("mailto:"):
        return label or target.removeprefix("mailto:")
    url = _PERMALINK.sub(r"\1", target)
    if code:
        return label or url
    if not label or label == target or target.split("://")[-1].rstrip("/") == label.rstrip("/"):
        return url
    return f"[{label}]({url})"


def message_text(message: Json, user_name: Callable[[str], str]) -> str:
    """The message's own text. Link previews and quoted messages are left out: a preview can carry text
    from a private channel or document that this channel's readers cannot open."""
    text = message.get("text") or ""
    if not text.strip():
        text = "\n".join(_block_text(b) for b in message.get("blocks") or [])
    parts = [text]
    for attachment in message.get("attachments") or []:
        if _is_preview(attachment):
            continue
        fields = [f"{f.get('title', '')}: {f.get('value', '')}" for f in attachment.get("fields") or []]
        own = [attachment.get("pretext"), attachment.get("title"), attachment.get("text"), *fields]
        parts += [p for p in own if p] or [attachment.get("fallback") or ""]
    names = [f.get("title") or f.get("name") for f in message.get("files") or []]
    parts += [f"[file: {html.escape(name, quote=False)}]" for name in names if name]
    return plain_text("\n".join(p for p in parts if p.strip()), user_name)


def _is_preview(attachment: Json) -> bool:
    return any(attachment.get(k) for k in ("from_url", "original_url", "is_msg_unfurl", "is_share",
                                           "channel_id", "is_app_unfurl", "app_unfurl_url"))


def _block_text(node: Any) -> str:
    """Text of Block Kit content, written back as Slack markup."""
    if isinstance(node, list):
        return "".join(map(_block_text, node))
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "channel":
        return f"<#{node.get('channel_id')}>"
    if kind == "user":
        return f"<@{node.get('user_id')}>"
    if kind == "link" and node.get("url"):
        return f"<{node['url']}|{node.get('text') or node['url']}>"
    if kind in ("text", "plain_text"):
        return html.escape(node.get("text") or "", quote=False)
    if kind == "mrkdwn":
        return node.get("text") or ""
    inner = "".join(_block_text(node.get(k)) for k in ("text", "fields", "elements"))
    if kind == "rich_text_preformatted":
        return f"```{inner}```"
    return inner + "\n" if kind in ("rich_text_section", "section", "header", "context") else inner


# --- Records ------------------------------------------------------------------------------------------

def channel_id(channel: str) -> str:
    return f"slack:channel:{channel}"


def user_id(user: str) -> str:
    return f"slack:user:{user}"


def message_id(channel: str, ts: str) -> str:
    return f"slack:msg:{channel}/{ts}"


def ts_time(ts: str) -> datetime:
    """Exact to the microsecond, which a float is not guaranteed to be."""
    seconds, _, fraction = str(ts).partition(".")
    return datetime.fromtimestamp(int(seconds), UTC) + timedelta(microseconds=int(fraction[:6].ljust(6, "0")))


def time_ts(at: datetime) -> str:
    return f"{int(at.timestamp())}.{at.microsecond:06d}"


def is_home(user: Json, team: str) -> bool:
    """Whether the account belongs to our workspace, not to a company we share a channel with."""
    return user.get("team_id") == team or team in ((user.get("enterprise_user") or {}).get("teams") or [])


def is_full_member(user: Json, team: str) -> bool:
    """Only a full member can open every public channel. Anything missing or unclear counts as no."""
    return (is_home(user, team) and user.get("is_restricted") is False
            and user.get("is_ultra_restricted") is False and user.get("id") != "USLACKBOT"
            and not any(user.get(k) for k in ("is_bot", "is_stranger", "is_invited_user", "deleted")))


def display_name(user: Json) -> str:
    profile = user.get("profile") or {}
    return (profile.get("display_name") or profile.get("real_name") or user.get("real_name")
            or user.get("name") or user.get("id") or "unknown")


def principal(user: Json, team: str) -> Principal:
    # Another company's administrators choose their users' addresses, so those prove nothing here.
    email = (user.get("profile") or {}).get("email") if is_home(user, team) else None
    return Principal(
        id=user_id(user["id"]), source="slack", kind="user", name=display_name(user), email=email,
        email_verified=bool(email) and user.get("is_email_confirmed") is True,
        is_member=is_full_member(user, team), active=not user.get("deleted"))


def is_private(channel: Json) -> bool:
    return channel.get("is_private") is not False or any(
        channel.get(k) for k in ("is_group", "is_im", "is_mpim"))


def channel_kind(channel: Json) -> str:
    if channel.get("is_im"):
        return "direct_message"
    if channel.get("is_mpim"):
        return "group_message"
    return "private_channel" if is_private(channel) else "public_channel"


def make_item(channel: str, message: Json, user_name: Callable[[str], str],
              base_url: str | None) -> Item | None:
    """None for joins, renames, deletion markers and other messages without content of their own."""
    ts = message.get("ts")
    if not ts or message.get("subtype") not in CONTENT_SUBTYPES or message.get("hidden"):
        return None
    body = message_text(message, user_name)
    if not body:
        return None
    user = message.get("user")
    if user:
        author = user_name(user)
    else:
        author = message.get("username") or (message.get("bot_profile") or {}).get("name") or "a bot"
    root = message.get("thread_ts") or ts
    edited = (message.get("edited") or {}).get("ts") or ts
    shared = [a["from_url"] for a in message.get("attachments") or []
              if a.get("is_share") and a.get("from_url")]
    created = ts_time(ts)
    return Item(
        id=message_id(channel, ts), source="slack", container_id=channel_id(channel), kind="message",
        # Replies are found through their root, so the root's title says what the thread is about.
        title=author if root != ts else f"{author}: {_headline(body)}",
        body=body, created_at=created, updated_at=max(created, ts_time(edited)),
        author_id=user_id(user) if user else None,
        url=f"{base_url}archives/{channel}/p{ts.replace('.', '')}" if base_url else None,
        thread_id=message_id(channel, root),
        properties={"linked_urls": [_PERMALINK.sub(r"\1", u) for u in shared]} if shared else {})


def _headline(body: str) -> str:
    """The start of the text without URLs: cut in half, a URL would point at something else."""
    text = re.sub(r"\[([^\]\n]*)\]\(https?://[^)\s]*\)", r"\1", body[:2000])
    text = re.sub(r"https?://\S+", "", text).replace("```", " ")
    return textwrap.shorten(text, 100, placeholder=" ...")


# --- Web API ------------------------------------------------------------------------------------------

class SlackError(RuntimeError):
    def __init__(self, method: str, code: str):
        super().__init__(f"Slack {method} failed: {code}")
        self.code = code
        self.temporary = code in TEMPORARY or code.startswith(("http_5", "network"))


class SlackApi:
    """Adds to http.Api what is particular to Slack: limits per method, and errors sent with status 200."""

    def __init__(self, token: str, client: httpx.Client | None = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        client = client or httpx.Client(timeout=30)
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._sent: dict[str, deque[float]] = defaultdict(deque)
        # One Api per method, because a method that is limited must not hold up the others.
        self._apis: dict[str, Api] = defaultdict(lambda: Api(
            "https://slack.com/api/", lambda: {"Authorization": f"Bearer {token}"}, client=client,
            now=clock, sleep=sleep, tries=5))

    def call(self, method: str, **params: Any) -> Json:
        for attempt in range(5):
            self._wait_turn(method)
            try:
                data = self._apis[method].post(method, data=params).json()
            except RateLimited as e:
                raise SlackError(method, "ratelimited") from e
            except HttpError as e:
                raise SlackError(method, f"http_{e.status}" if e.status else "network") from e
            if data.get("ok"):
                return data
            error = SlackError(method, data.get("error", "unknown_error"))
            if not error.temporary:
                break
            if attempt < 4:
                self._sleep(2.0 ** attempt)
        raise error

    def pages(self, method: str, **params: Any) -> Iterator[Json]:
        """Every page, or an exception. Never a silently shortened list."""
        cursor = ""
        while True:
            page = self.call(method, **params, **({"cursor": cursor} if cursor else {}))
            yield page
            following = (page.get("response_metadata") or {}).get("next_cursor") or ""
            if not following:
                return
            if following == cursor:
                raise SlackError(method, "repeated_cursor")
            cursor = following

    def _wait_turn(self, method: str) -> None:
        limit = LIMITS.get(method)
        while limit:
            with self._lock:
                sent, now = self._sent[method], self._clock()
                while sent and now - sent[0] >= 60:
                    sent.popleft()
                if len(sent) < limit:
                    sent.append(now)
                    return
                delay = 60 - (now - sent[0])
            self._sleep(delay)


# --- Connector ----------------------------------------------------------------------------------------

class SlackConnector:
    """Implements ports.Connector, plus listen() for Socket Mode.

    One sync() call re-reads old messages for at most `budget`, so that access checks are not kept waiting
    during a backfill of days. The cursor continues where it stopped.
    """
    source = "slack"

    def __init__(self, token: str, client: httpx.Client | None = None, *, app_token: str | None = None,
                 direct_messages: bool = False, budget: timedelta = timedelta(minutes=10),
                 poll_every: timedelta = timedelta(minutes=15),
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep,
                 connect: Callable[[str], AbstractContextManager[Any]] = websocket_connect):
        self.api = SlackApi(token, client, clock, sleep)
        self._app_api = SlackApi(app_token, client, clock, sleep) if app_token else None
        self._types = "public_channel,private_channel" + (",mpim,im" if direct_messages else "")
        self._budget, self._poll_every, self._now, self._connect = budget, poll_every, now, connect
        self.team = self.bot_user = ""
        self.base_url: str | None = None
        # sync, access and listen share this state from their own threads. Never wait or call Slack inside.
        self._lock = threading.Lock()
        self._users: dict[str, Json] = {}
        self._unsent: dict[str, Principal] = {}     # people met outside the user list
        self._channels: dict[str, Json] = {}        # last seen, for channels the bot is in
        self._announced: set[str] = set()           # containers sent by this process
        self._events_done: OrderedDict[str, None] = OrderedDict()

    # Reading current state

    def _start(self) -> Iterator[SyncBatch]:
        if not self._users:
            yield self._read_users()

    def _read_users(self) -> SyncBatch:
        observed = self._now()
        me = self.api.call("auth.test")
        self.team, self.bot_user, self.base_url = me["team_id"], me["user_id"], me.get("url")
        users = {u["id"]: u for page in self.api.pages("users.list", limit=200) for u in page["members"]}
        self._users = users
        return SyncBatch("slack", observed, principals=[principal(u, self.team) for u in users.values()])

    def _list_channels(self) -> dict[str, Json]:
        found = {c["id"]: c for page in self.api.pages("users.conversations", types=self._types, limit=200,
                                                       exclude_archived="false") for c in page["channels"]}
        with self._lock:
            self._channels = found
            self._announced &= found.keys()
        return dict(found)

    def current_channels(self) -> frozenset[str]:
        """Slack ids of the channels the bot was in when last listed."""
        with self._lock:
            return frozenset(self._channels)

    def _user(self, user: str) -> Json:
        known = self._users.get(user)
        if known is None:
            try:
                known = self.api.call("users.info", user=user)["user"]
            except SlackError:
                known = {"id": user}
            with self._lock:
                self._users[user] = known
                if "team_id" in known:
                    self._unsent[user] = principal(known, self.team)
        return known

    def user_name(self, user: str) -> str:
        return display_name(self._user(user))

    def container(self, channel: Json, observed: datetime, *, without: str | None = None) -> Container:
        """The channel with its current readers. If a private channel's members cannot be read, nobody."""
        cid = channel["id"]
        with self._lock:
            self._channels[cid] = channel
            self._announced.add(cid)
        try:
            members = {m for page in self.api.pages("conversations.members", channel=cid, limit=200)
                       for m in page["members"]} - {without}
            complete = True
        except SlackError:
            members, complete = set(), False
        if is_private(channel):
            acl = Acl("restricted", frozenset(map(user_id, members)), observed, complete)
        else:
            # Full members come from the mode. Guests and outsiders must be in the channel; if the list
            # failed they are left out, which only removes access.
            others = {m for m in members if not is_full_member(self._user(m), self.team)}
            acl = Acl("members", frozenset(map(user_id, others)), observed)
        if channel.get("is_im"):
            name = f"Direct message with {self.user_name(channel.get('user') or '')}"
        elif channel.get("is_mpim"):
            name = "Group message: " + ", ".join(sorted(self.user_name(m) for m in members))
        else:
            name = f"#{channel.get('name') or cid}"
        url = f"{self.base_url}archives/{cid}" if self.base_url else None
        return Container(channel_id(cid), "slack", channel_kind(channel), name, acl, url)

    def _batch(self, observed: datetime, **parts: Any) -> SyncBatch:
        batch = SyncBatch("slack", observed, **parts)
        with self._lock:
            batch.principals += self._unsent.values()
            self._unsent.clear()
        return batch

    def _read_page(self, channel: str, latest: str, oldest: str, threads_since: str = "0",
                   ) -> tuple[SyncBatch, str]:
        """Messages in [bottom, latest) with their threads, and `bottom`, which is `oldest` when done."""
        observed = self._now()
        for page in self.api.pages("conversations.history", channel=channel, latest=latest, oldest=oldest,
                                   limit=200):
            if page["messages"]:
                break
        messages = page["messages"]
        more = bool(messages and page.get("has_more"))
        bottom = min((m["ts"] for m in messages), key=float) if more else oldest

        items = self._items(channel, messages)
        if more:
            after = ts_time(bottom)
        else:
            after = None if float(oldest) == 0 else ts_time(oldest) + timedelta(microseconds=1)
        scans = [Scan(channel_id(channel), frozenset(items), after, ts_time(latest))]
        for root in messages:
            if not root.get("reply_count") or root.get("thread_ts", root["ts"]) != root["ts"]:
                continue
            if float(root.get("latest_reply") or "inf") < float(threads_since):
                continue
            try:
                replies = [m for page in self.api.pages("conversations.replies", channel=channel,
                                                        ts=root["ts"], limit=200) for m in page["messages"]]
            except SlackError as e:
                if e.code != "thread_not_found":
                    raise
                continue
            thread = self._items(channel, replies)
            items |= thread
            scans.append(Scan(channel_id(channel), frozenset(thread),
                              thread_id=message_id(channel, root["ts"])))
        return self._batch(observed, items=list(items.values()), scans=scans), bottom

    def _items(self, channel: str, messages: Iterable[Json]) -> dict[str, Item]:
        made = (make_item(channel, m, self.user_name, self.base_url) for m in messages)
        return {item.id: item for item in made if item}

    # ports.Connector

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        """Cursor per channel: `hi` newest message polled, `lo` how far down this pass has read ("0" when
        finished), `polled` and `finished` epoch seconds, `about` the facts that decide who may read it,
        `inc` the store's incarnation of the container that this progress belongs to."""
        started = self._now()
        state: dict[str, Json] = json.loads(cursor) if cursor else {}
        yield from self._start()
        observed = self._now()
        channels = self._list_channels()
        for cid in [c for c, s in state.items()
                    if c not in channels or s["inc"] != incarnation(channel_id(c))]:
            del state[cid]
        yield self._batch(observed, all_containers=frozenset(map(channel_id, channels)),
                          cursor=json.dumps(state))
        for cid, channel in channels.items():
            about = [channel_kind(channel), channel.get("name"), bool(channel.get("is_ext_shared"))]
            if state.get(cid, {}).get("about") == about:
                continue
            yield self._batch(observed, containers=[self.container(channel, observed)])
            stored = incarnation(channel_id(cid))
            if stored is None:      # not accepted, for example because it was just removed again
                state.pop(cid, None)
                continue
            top = time_ts(self._now())
            if state.get(cid, {}).get("inc") != stored:
                state[cid] = {"hi": top, "lo": top, "polled": float(top), "inc": stored}
            state[cid]["about"] = about

        failed: set[str] = set()
        for cid, s in state.items():
            if self._now().timestamp() - s["polled"] < self._poll_every.total_seconds():
                continue
            try:
                yield from self._poll(cid, state)
            except SlackError as e:
                self._channel_failed(e, cid, failed)

        first = True
        while first or self._now() - started < self._budget:
            first = False
            unfinished = [c for c, s in state.items() if s["lo"] != "0" and c not in failed]
            if not unfinished:
                due = self._now() - REREAD_EVERY
                again = [s for c, s in state.items() if c not in failed and s["finished"] < due.timestamp()]
                if not again:
                    break
                for s in again:
                    s["lo"] = time_ts(self._now())
                continue
            # Newest first over all channels, so every channel's last 90 days come before older history.
            cid = max(unfinished, key=lambda c: float(state[c]["lo"]))
            try:
                batch, state[cid]["lo"] = self._read_page(cid, state[cid]["lo"], "0")
            except SlackError as e:
                self._channel_failed(e, cid, failed)
                continue
            if state[cid]["lo"] == "0":
                state[cid]["finished"] = self._now().timestamp()
            batch.cursor = json.dumps(state)
            yield batch
        yield self._batch(self._now(), cursor=json.dumps(state))

    @staticmethod
    def _channel_failed(error: SlackError, channel: str, failed: set[str]) -> None:
        """The bot may be removed while we read: skip the channel, and the next listing decides."""
        if error.code not in ("channel_not_found", "not_in_channel", "is_archived"):
            raise error
        failed.add(channel)

    def _poll(self, channel: str, state: dict[str, Json]) -> Iterator[SyncBatch]:
        """New messages, plus edits, deletions and new replies among the last two days' messages."""
        s, now = state[channel], self._now()
        oldest = min(s["hi"], time_ts(now - POLL_WINDOW), key=float)
        since = time_ts(datetime.fromtimestamp(s["polled"], UTC) - timedelta(hours=1))
        bottom, newest = time_ts(now), s["hi"]
        while bottom != oldest:
            batch, bottom = self._read_page(channel, bottom, oldest, since)
            newest = max([newest, *(i.id.rpartition("/")[2] for i in batch.items)], key=float)
            if bottom == oldest:
                # Only now is the whole range read. Stopping earlier must repeat it.
                s["hi"], s["polled"] = newest, now.timestamp()
                batch.cursor = json.dumps(state)
            yield batch

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        """Every channel with its readers now. The sweep adds deletions of the last 30 days; older ones are
        found by sync(), which can resume."""
        yield self._read_users()
        listed = self._now()
        channels = self._list_channels()
        yield self._batch(listed, all_containers=frozenset(map(channel_id, channels)))
        for cid in sorted(channels, key=lambda c: not is_private(channels[c])):
            if self._now() - listed > RELIST_AFTER:
                listed = self._now()
                self._list_channels()
            channel = self._channels.get(cid)
            if channel:
                yield self._batch(listed, containers=[self.container(channel, listed)])
        if not sweep:
            return
        failed: set[str] = set()
        started = self._now()
        oldest = time_ts(started - SWEEP_WINDOW)
        for cid in self.current_channels():
            bottom = time_ts(self._now())
            while bottom != oldest and self._now() - started < self._budget:
                try:
                    batch, bottom = self._read_page(cid, bottom, oldest)
                except SlackError as e:
                    self._channel_failed(e, cid, failed)
                    break
                batch.items = []
                yield batch

    # Socket Mode

    def listen(self, stop: threading.Event) -> Iterator[SyncBatch]:
        """Events as they happen. An event is acknowledged when the caller asks for the next batch, so one
        that was not applied comes again."""
        if not self._app_api:
            raise ValueError("Socket Mode needs the app-level token (xapp-...)")
        yield from self._start()
        failures = 0
        while not stop.is_set():
            try:
                with self._connect(self._app_api.call("apps.connections.open")["url"]) as socket:
                    while not stop.is_set():
                        try:
                            envelope = json.loads(socket.recv(timeout=1))
                        except TimeoutError:
                            continue
                        failures = 0
                        if envelope.get("type") == "disconnect":
                            if envelope.get("reason") == "link_disabled":
                                raise SlackError("Socket Mode", "link_disabled")
                            break
                        if envelope.get("type") == "events_api":
                            yield from self._once(envelope.get("payload") or {})
                        if envelope.get("envelope_id"):
                            socket.send(json.dumps({"envelope_id": envelope["envelope_id"]}))
            except (WebSocketException, OSError, SlackError) as e:
                if isinstance(e, SlackError) and not e.temporary:
                    raise
                failures += 1
                stop.wait(min(60, 2 ** failures))

    def _once(self, payload: Json) -> Iterator[SyncBatch]:
        key = payload.get("event_id") or ""
        if key in self._events_done:
            return
        yield from self.on_event(payload)
        if key:
            self._events_done[key] = None
            if len(self._events_done) > 10_000:
                self._events_done.popitem(last=False)

    def on_event(self, payload: Json) -> Iterator[SyncBatch]:
        event = payload.get("event") or {}
        kind, channel = event.get("type"), event.get("channel")
        if isinstance(channel, dict):       # rename events carry an object
            channel = channel.get("id")
        if kind in ("user_change", "team_join"):
            yield from self._user_changed(event)
        elif kind == "channel_id_changed":
            yield self._removed(event["old_channel_id"])
            yield from self._refresh(event["new_channel_id"])
        elif kind == "message" and channel:
            yield from self._message_event(channel, event, payload)
        elif not channel:
            return
        elif (kind in ("channel_deleted", "group_deleted", "channel_left", "group_left")
              or (kind == "member_left_channel" and event.get("user") == self.bot_user)):
            yield self._removed(channel)
        elif kind == "member_left_channel":
            # Slack's member list can lag behind its own event.
            yield from self._refresh(channel, without=event.get("user"))
        elif kind in ("member_joined_channel", "channel_rename", "group_rename", "channel_archive",
                      "group_archive", "channel_unarchive", "group_unarchive", "channel_shared",
                      "channel_unshared"):
            yield from self._refresh(channel)

    def _user_changed(self, event: Json) -> Iterator[SyncBatch]:
        user = event.get("user") or {}
        known = self._users.get(user.get("id"), {})
        if user.get("id") and user.get("updated", 0) >= known.get("updated", 0):
            with self._lock:
                self._users[user["id"]] = user
            observed = ts_time(event["event_ts"]) if event.get("event_ts") else self._now()
            yield self._batch(observed, principals=[principal(user, self.team)])

    def _message_event(self, channel: str, event: Json, payload: Json) -> Iterator[SyncBatch]:
        subtype = event.get("subtype")
        if subtype in ("channel_convert_to_private", "channel_convert_to_public"):
            yield from self._refresh(channel, private=subtype.endswith("private"))
            return
        at = event.get("event_ts") or event.get("ts") or payload.get("event_time")
        observed = ts_time(str(at)) if at else self._now()
        if subtype == "message_deleted":
            yield self._message_gone(channel, event.get("deleted_ts"), observed)
            return
        message = event.get("message") or {} if subtype == "message_changed" else event
        item = make_item(channel, message, self.user_name, self.base_url)
        if item is None:
            if subtype == "message_changed":
                yield self._message_gone(channel, message.get("ts"), observed)
            return
        if channel not in self._announced:
            yield from self._refresh(channel)
        if channel in self._channels:
            yield self._batch(observed, items=[item])

    def _message_gone(self, channel: str, ts: str | None, observed: datetime) -> SyncBatch:
        gone = [message_id(channel, ts)] if ts else []
        return self._batch(max(observed, self._now()), deleted_items=gone)

    def _removed(self, channel: str) -> SyncBatch:
        with self._lock:
            self._channels.pop(channel, None)
            self._announced.discard(channel)
        return self._batch(self._now(), deleted_containers=[channel_id(channel)])

    def _refresh(self, channel: str, *, without: str | None = None, private: bool = False,
                 ) -> Iterator[SyncBatch]:
        """Read one channel's state back. When that fails, nobody may read it until access() succeeds."""
        observed = self._now()
        try:
            found = self.api.call("conversations.info", channel=channel)["channel"]
        except SlackError as e:
            if e.code == "channel_not_found":
                yield self._removed(channel)
                return
            known = self._channels.get(channel, {})
            with self._lock:
                self._announced.discard(channel)
            yield self._batch(observed, containers=[Container(
                channel_id(channel), "slack", channel_kind(known), f"#{known.get('name') or channel}",
                Acl("restricted", frozenset(), observed, complete=False))])
            return
        if (found.get("is_im") or found.get("is_mpim")) and "mpim" not in self._types:
            return
        if found.get("is_member") is False:
            yield self._removed(channel)
            return
        if private:
            found = found | {"is_private": True}
        yield self._batch(observed, containers=[self.container(found, observed, without=without)])
