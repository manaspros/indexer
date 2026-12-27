"""Slack, through an app the customer creates in their own workspace from slack_manifest.json.

The bot token reads only the channels the bot was invited to. Events (listen) are the fast path and only
ever carry hints: for anything about access, the current state is read back from Slack. Polling (sync)
and access() repair whatever an event missed. sync() never stops re-reading history: after the first pass
it starts over, newest first, which is how lost edits and deletions of old messages are found: within 15
minutes for messages (and replies to messages) of the last two days, otherwise within 24 hours plus the time
one pass takes. That time is set by the number of threads: at Slack's 50 requests a minute, 3,000 an hour.

If Slack changes a channel's id (it does when a private channel is shared with another company), the event
names both ids. If the event is lost, the API offers no way to ask for the former id, so sync() compares when
and by whom the channels were created. Slack documents both fields, but not that they survive the change.
It remembers the last 1,000 channels that vanished, for 90 days each. After that, or if sync() never saw the
channel under its old id, the link is lost: an exclusion of the old id then no longer covers the new one.
Until sync() has made this comparison, messages from events are not stored. It finds them itself soon after.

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
import random
import re
import textwrap
import threading
import time
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect as websocket_connect

from ..models import Acl, Container, Item, Principal, Scan, SyncBatch
from ..ports import Unfinished
from .http import Api, HttpError, Outlasted, RateLimited

Json = dict[str, Any]

HIDDEN_CHANNEL = "[a channel not shown here]"
CONTENT_SUBTYPES = {None, "bot_message", "me_message", "file_share", "thread_broadcast",
                    "assistant_app_thread", "document_mention"}

POLL_WINDOW = timedelta(days=2)
SWEEP_WINDOW = timedelta(days=30)
RETRIES = 50                    # failed messages and threads tried again per channel and sync
REREAD_EVERY = timedelta(hours=24)
GONE_FOR, GONE_MOST = timedelta(days=90), 1000      # vanished channels remembered, to recognise a new id
RELIST_AFTER = timedelta(minutes=5)

# Requests a minute, from each method's reference page. Slack's terms forbid exceeding them on purpose.
LIMITS = {"users.list": 20, "conversations.members": 100, "users.info": 100, "conversations.history": 50,
          "conversations.replies": 50, "conversations.info": 50, "users.conversations": 50}
# The bot's scopes, as in slack_manifest.json, and those that direct messages need on top
SCOPES = ("channels:history", "channels:read", "groups:history", "groups:read", "users:read",
          "users:read.email")
DIRECT_SCOPES = ("im:history", "im:read", "mpim:history", "mpim:read")
_SCOPE_NAMES = re.compile(r"[a-z_.]+(:[a-z_.]+)+(,[a-z_.]+(:[a-z_.]+)+)*")
TEMPORARY = {"internal_error", "fatal_error", "service_unavailable", "request_timeout", "ratelimited",
             "fetch_members_failed", "team_added_to_org", "external_channel_migrating"}
# These concern the whole connection, so they end a run. Any other error is about one channel or thread.
STOPS = {"invalid_auth", "not_authed", "account_inactive", "token_revoked", "token_expired",
         "org_login_required", "ratelimited", "accesslimited", "http_401"}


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


def _made(channel: Json) -> list[Any] | None:
    """When and by whom a channel was created. Used to recognise it if its id changes."""
    created, creator = channel.get("created"), channel.get("creator")
    return [created, creator] if created and creator else None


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
    url = f"{base_url}archives/{channel}/p{ts.replace('.', '')}" if base_url else None
    if url and root != ts:
        url += f"?thread_ts={root}&cid={channel}"      # or Slack opens the channel, not the thread
    return Item(
        id=message_id(channel, ts), source="slack", container_id=channel_id(channel), kind="message",
        # Replies are found through their root, so the root's title says what the thread is about.
        title=author if root != ts else f"{author}: {_headline(body)}",
        body=body, created_at=created, updated_at=max(created, ts_time(edited)),
        author_id=user_id(user) if user else None,
        url=url,
        thread_id=message_id(channel, root),
        properties={"linked_urls": [_PERMALINK.sub(r"\1", u) for u in shared]} if shared else {})


def _headline(body: str) -> str:
    """The start of the text without URLs: cut in half, a URL would point at something else."""
    text = re.sub(r"\[([^\]\n]*)\]\(https?://[^)\s]*\)", r"\1", body[:2000])
    text = re.sub(r"https?://\S+", "", text).replace("```", " ")
    return textwrap.shorten(text, 100, placeholder=" ...")


# --- Web API ------------------------------------------------------------------------------------------

class SlackError(RuntimeError):
    def __init__(self, method: str, code: str, needed: object = ""):
        # Only what looks like scope names: this is shown to people and written to logs.
        self.needed = needed if isinstance(needed, str) and _SCOPE_NAMES.fullmatch(needed) else ""
        wants = f" (needs {self.needed})" if self.needed else ""
        super().__init__(f"Slack {method} failed: {code}{wants}")
        self.code = code
        self.retry_at: float | None = None      # set for a rate limit, so that the next run waits
        self.temporary = code in TEMPORARY or code.startswith(("http_5", "network"))
        self.stops = code in STOPS


UNREADABLE = (AttributeError, KeyError, TypeError, ValueError)     # data in a shape we do not expect
FAILURES = (SlackError, *UNREADABLE)


def _reason(error: Exception) -> str:
    if not isinstance(error, SlackError):
        return f"unexpected data, {type(error).__name__}"
    if error.code == "ratelimited":
        return "rate limited"
    return f"{error.code}, needs {error.needed}" if error.needed else error.code


def channels_importing(cursor: str | None) -> int | None:
    """How many channels' old history is not completely read yet, from sync()'s cursor. None: not started."""
    if cursor is None:
        return None
    return sum("finished" not in state for state in json.loads(cursor)["channels"].values())


class SlackApi:
    """Adds to http.Api what is particular to Slack: limits per method, and errors sent with status 200."""

    def __init__(self, token: str, client: httpx.Client | None = None,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep):
        client = client or httpx.Client(timeout=30)
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._sent: dict[str, deque[float]] = defaultdict(deque)
        self.scopes: set[str] | None = None     # what the token may do, if Slack's answers say so
        # One Api per method, because a method that is limited must not hold up the others.
        self._apis: dict[str, Api] = defaultdict(lambda: Api(
            "https://slack.com/api/", lambda: {"Authorization": f"Bearer {token}"}, client=client,
            now=clock, sleep=sleep, tries=5))

    def call(self, method: str, **params: Any) -> Json:
        for attempt in range(5):
            self._wait_turn(method)
            try:
                response = self._apis[method].post(method, data=params)
                data = response.json()
            except RateLimited as e:
                limited = SlackError(method, "ratelimited")
                limited.retry_at = e.retry_at
                limited.stops = not isinstance(e, Outlasted)    # else only this request: go on with others
                raise limited from e
            except HttpError as e:
                raise SlackError(method, f"http_{e.status}" if e.status else "network") from e
            if scopes := response.headers.get("x-oauth-scopes"):
                self.scopes = {scope.strip() for scope in scopes.split(",")}
            if data.get("ok"):
                return data
            error = SlackError(method, data.get("error", "unknown_error"), data.get("needed"))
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
        self._checked: set[str] = set()             # sync() looked for a former id, so events may be stored
        self._events_done: OrderedDict[str, None] = OrderedDict()
        # Channels the current sweep has yet to check -> how far down it got. Used by the sweep only.
        self._sweep: dict[str, str | None] = {}

    def check(self) -> list[str]:
        """For setup: try what the connector reads. Raises SlackError, which names a missing permission, and
        returns warnings: what will not work, and what could not be tried."""
        direct = "im" in self._types.split(",")
        self.api.call("auth.test")
        notes = []
        if self.api.scopes is not None:
            wanted = SCOPES + (DIRECT_SCOPES if direct else ())
            if "users:read.email" not in self.api.scopes:     # syncing works without it
                notes.append("slack: without users:read.email, Slack gives no email addresses, so nobody is "
                             "matched to their account by email. Add it to the app, or link people with "
                             "`indexer people link`.")
                wanted = tuple(scope for scope in wanted if scope != "users:read.email")
            if lacking := [scope for scope in wanted if scope not in self.api.scopes]:
                raise SlackError("setup check", "missing_scope", ",".join(lacking))
        self.api.call("users.list", limit=1)
        first: dict[str, str] = {}
        for cid, channel in self._list_channels().items():
            first.setdefault(channel_kind(channel), cid)
        history = {"public_channel": "channels:history", "private_channel": "groups:history"}
        if direct:
            history |= {"direct_message": "im:history", "group_message": "mpim:history"}
        untried = []
        for kind, scope in history.items():
            try:
                if kind in first:
                    self.api.call("conversations.history", channel=first[kind], limit=1)
                    continue
            except SlackError as e:
                if e.needed or e.stops or e.code in ("missing_scope", "ratelimited"):
                    raise
            untried.append(scope)
        if untried and self.api.scopes is None:
            notes.append(f"slack: {', '.join(untried)} not checked: there was no such channel, or it could "
                         "not be read. Invite the app to one and connect again to check.")
        return notes

    # Reading current state

    def _start(self, problems: dict[str, str]) -> Iterator[SyncBatch]:
        if not self._users:
            yield self._read_users(problems)

    def _read_users(self, problems: dict[str, str]) -> SyncBatch:
        observed = self._now()
        me = self.api.call("auth.test")
        self.team, self.bot_user, self.base_url = me["team_id"], me["user_id"], me.get("url")
        users, principals = {}, []
        for user in [u for page in self.api.pages("users.list", limit=200) for u in page["members"]]:
            try:
                principals.append(principal(user, self.team))
                users[user["id"]] = user
            except UNREADABLE as e:     # not sent, so the account's access ends when its last reading is old
                problems[f"user {user.get('id') if isinstance(user, dict) else '?'}"] = _reason(e)
        self._users = users
        return SyncBatch("slack", observed, principals=principals)

    def _skip(self, error: Exception, what: str, problems: dict[str, str]) -> None:
        """Note a failure and carry on, unless it concerns the whole connection."""
        if isinstance(error, SlackError):
            if error.stops:
                raise error
            if error.temporary and error.code != "ratelimited":
                self.api.call("auth.test")      # raises if Slack is down for every channel
        problems[what] = _reason(error)

    def _skip_channel(self, error: Exception, channel: str, problems: dict[str, str]) -> None:
        """Not a failure if the bot was removed while we read."""
        gone = isinstance(error, SlackError) and error.code in ("channel_not_found", "not_in_channel")
        if not gone or channel in self._list_channels():
            self._skip(error, channel, problems)

    @staticmethod
    def _finish(problems: dict[str, str]) -> None:
        if problems:
            shown = [f"{what} ({why})" for what, why in list(problems.items())[:20]]
            more = f" and {len(problems) - 20} more" if len(problems) > 20 else ""
            raise Unfinished(f"slack: everything else was done, but not {', '.join(shown)}{more}")

    def _list_channels(self) -> dict[str, Json]:
        found = {c["id"]: c for page in self.api.pages("users.conversations", types=self._types, limit=200,
                                                       exclude_archived="false") for c in page["channels"]}
        with self._lock:
            self._channels = found
            self._announced &= found.keys()
            self._checked &= found.keys()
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

    def container(self, channel: Json, observed: datetime, *, without: str | None = None,
                  ) -> tuple[Container, Exception | None]:
        """The channel with its current readers, and why the list could not be read, if so. Then nobody may
        read a private channel."""
        cid = channel["id"]
        with self._lock:
            self._channels[cid] = channel
            self._announced.add(cid)
        try:
            members = {m for page in self.api.pages("conversations.members", channel=cid, limit=200)
                       for m in page["members"]} - {without}
            error = None
        except FAILURES as e:
            members, error = set(), e
        if is_private(channel):
            acl = Acl("restricted", frozenset(map(user_id, members)), observed,
                      complete=error is None)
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
        return Container(channel_id(cid), "slack", channel_kind(channel), name, acl, url), error

    def _batch(self, observed: datetime, **parts: Any) -> SyncBatch:
        batch = SyncBatch("slack", observed, **parts)
        with self._lock:
            batch.principals += self._unsent.values()
            self._unsent.clear()
        return batch

    def _read_page(self, channel: str, state: Json, latest: str, oldest: str, stored: Iterable[str] = (),
                   threads_since: str = "0") -> tuple[SyncBatch, str]:
        """Messages in [bottom, latest) with their threads, and `bottom`, which is `oldest` when done.

        `stored` are the roots of threads whose replies the store has. If Slack shows such a root without
        replies, or not at all, the stored replies were deleted.
        `state["bad"]` keeps what failed: the ts of a message, or of a thread's root, and the reason."""
        observed = self._now()
        for page in self.api.pages("conversations.history", channel=channel, latest=latest, oldest=oldest,
                                   limit=200):
            if page["messages"]:
                break
        messages = page["messages"]
        more = bool(messages and page.get("has_more"))
        bottom = min((m["ts"] for m in messages), key=float) if more else oldest
        if more:
            after = ts_time(bottom)
        else:
            after = None if float(oldest) == 0 else ts_time(oldest) + timedelta(microseconds=1)

        def in_page(ts: str) -> bool:
            return float(ts) < float(latest) and (float(ts) >= float(bottom) if more
                                                  else float(ts) > float(oldest))
        bad: dict[str, str] = {}
        items, scans = self._items(channel, messages, bad), []
        with_replies = {m["ts"]: m.get("latest_reply") or "inf" for m in messages
                        if m.get("reply_count") and m.get("thread_ts", m["ts"]) == m["ts"]}
        shown = {m["ts"] for m in messages}
        emptied = {ts for ts in stored if in_page(ts)} - with_replies.keys()
        for ts in emptied & shown:
            scans.append(Scan(channel_id(channel), frozenset({message_id(channel, ts)}),
                              thread_id=message_id(channel, ts)))
        for ts in [ts for ts, last in with_replies.items() if float(last) >= float(threads_since)] + sorted(
                emptied - shown):
            thread, scan = self._read_thread(channel, ts, bad)
            if scan and not scan.ids:
                items.pop(message_id(channel, ts), None)        # deleted since the page was read
            items |= thread
            scans += [scan] if scan else []
        scans.append(Scan(channel_id(channel), frozenset(items), after, ts_time(latest)))
        state["bad"] = {ts: why for ts, why in state.get("bad", {}).items() if not in_page(ts)} | bad
        return self._batch(observed, items=list(items.values()), scans=scans), bottom

    def _read_thread(self, channel: str, root: str, bad: dict[str, str],
                     ) -> tuple[dict[str, Item], Scan | None]:
        """A thread, or a single message. No Scan if it could not be read, so what is stored stays."""
        try:
            replies = [m for page in self.api.pages("conversations.replies", channel=channel, ts=root,
                                                    limit=200) for m in page["messages"]]
            if not replies:     # only an explicit thread_not_found proves that it is gone
                raise SlackError("conversations.replies", "empty_answer")
        except SlackError as e:
            if e.code in ("channel_not_found", "not_in_channel"):
                raise
            if e.code != "thread_not_found":
                self._skip(e, root, bad)
                return {}, None
            replies = []
        unread: dict[str, str] = {}
        thread = self._items(channel, replies, unread)
        if unread:
            bad[root] = next(iter(unread.values()))
        return thread, Scan(channel_id(channel), frozenset(thread), thread_id=message_id(channel, root))

    def _items(self, channel: str, messages: Iterable[Json], bad: dict[str, str]) -> dict[str, Item]:
        """A message we cannot parse is left out, so an older version of it is removed too: what it says now
        is unknown."""
        items = {}
        for message in messages:
            try:
                item = make_item(channel, message, self.user_name, self.base_url)
            except UNREADABLE as e:
                bad[message["ts"]] = _reason(e)
                continue
            if item:
                items[item.id] = item
        return items

    # ports.Connector

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        """The cursor has `channels` and `gone`: when and by whom each vanished channel was created, and when
        it vanished. Per channel: `hi` newest message polled, `lo` how far down this pass has read ("0" when
        finished), `polled` and `finished` epoch seconds, `about` the facts that decide who may read it,
        `inc` the store's incarnation of the container that this progress belongs to, `bad` what failed,
        `made` when and by whom the channel was created.
        An entry without `inc` is a channel whose container is not stored yet.

        A channel, thread or message that fails keeps its place in the cursor and is tried again next time.
        The others go on, and Unfinished is raised at the end."""
        started = self._now()
        saved = json.loads(cursor) if cursor else {}
        state: dict[str, Json] = saved.get("channels", {})
        gone: dict[str, list[Any]] = saved.get("gone", {})

        def progress() -> str:
            return json.dumps({"channels": state, "gone": gone})

        problems: dict[str, str] = {}
        yield from self._start(problems)
        observed = self._now()
        channels = self._list_channels()
        now = observed.timestamp()
        gone |= {c: [s["made"], now] for c, s in state.items() if s.get("made")}
        kept = sorted(((c, g) for c, g in gone.items()
                       if c not in channels and now - g[1] <= GONE_FOR.total_seconds()),
                      key=lambda entry: entry[1][1])
        gone = dict(kept[-GONE_MOST:])
        for cid in [c for c, s in state.items()
                    if c not in channels or s.get("inc", -1) != incarnation(channel_id(c))]:
            del state[cid]
        for cid, channel in channels.items():
            state.setdefault(cid, {"made": _made(channel)})
        yield self._batch(observed, all_containers=frozenset(map(channel_id, channels)), cursor=progress())
        for cid, channel in channels.items():
            about = [channel_kind(channel), channel.get("name"), bool(channel.get("is_ext_shared"))]
            if state[cid].get("about") == about:
                with self._lock:
                    self._checked.add(cid)
                continue
            container, error = self.container(channel, observed)
            # Two channels made in the same second by one person look alike. Naming both can only hide more.
            former = [c for c, (made, _) in gone.items() if made == _made(channel)]
            yield self._batch(observed, containers=[
                replace(container, formerly=channel_id(c)) for c in former] or [container])
            if error:
                self._skip(error, f"the members of {cid}", problems)
            stored = incarnation(channel_id(cid))
            if stored is None:      # not accepted, for example because it was just removed again
                del state[cid]
                continue
            top = time_ts(self._now())
            if state[cid].get("inc") != stored:
                state[cid] = {"hi": top, "lo": top, "polled": float(top), "inc": stored}
            state[cid] |= {"about": None if error else about, "made": _made(channel)}
            with self._lock:
                self._checked.add(cid)

        failed: set[str] = set()

        held: dict[str, set[str]] = {}

        def roots(cid: str) -> set[str]:
            """The stored threads that hold a reply, by their root's ts. Asked once per run, because it reads
            the whole channel. Threads stored during the run are checked by the next one."""
            if cid not in held:
                stored = reply_threads(channel_id(cid)) if reply_threads else ()
                held[cid] = {thread.rpartition("/")[2] for thread in stored}
            return held[cid]

        for cid, s in state.items():
            try:
                if s.get("bad"):
                    yield self._retry(cid, s)
                if self._now().timestamp() - s["polled"] >= self._poll_every.total_seconds():
                    yield from self._poll(cid, s, roots(cid), progress)
            except FAILURES as e:
                self._skip_channel(e, cid, problems)
                failed.add(cid)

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
            s = state[cid]
            try:
                batch, s["lo"] = self._read_page(cid, s, s["lo"], "0", roots(cid))
            except FAILURES as e:
                self._skip_channel(e, cid, problems)
                failed.add(cid)
                continue
            if s["lo"] == "0":
                s["finished"] = self._now().timestamp()
            batch.cursor = progress()
            yield batch
        yield self._batch(self._now(), cursor=progress())
        for cid, s in state.items():
            if bad := s.get("bad"):
                problems[f"{len(bad)} messages or threads in {cid}"] = next(iter(bad.values()))
        self._finish(problems)

    def _retry(self, channel: str, state: Json) -> SyncBatch:
        observed, items, scans = self._now(), {}, []
        for root in list(state["bad"])[:RETRIES]:
            why: dict[str, str] = {}
            thread, scan = self._read_thread(channel, root, why)
            items |= thread
            scans += [scan] if scan else []
            del state["bad"][root]
            state["bad"] |= why         # at the end, so that the others get their turn next time
        return self._batch(observed, items=list(items.values()), scans=scans)

    def _poll(self, channel: str, s: Json, stored: set[str], progress: Callable[[], str],
              ) -> Iterator[SyncBatch]:
        """New messages, plus edits, deletions and new replies among the last two days' messages."""
        now = self._now()
        oldest = min(s["hi"], time_ts(now - POLL_WINDOW), key=float)
        since = time_ts(datetime.fromtimestamp(s["polled"], UTC) - timedelta(hours=1))
        bottom, newest = time_ts(now), s["hi"]
        while bottom != oldest:
            batch, bottom = self._read_page(channel, s, bottom, oldest, stored, since)
            newest = max([newest, *(i.id.rpartition("/")[2] for i in batch.items)], key=float)
            if bottom == oldest:
                # Only now is the whole range read. Stopping earlier must repeat it.
                s["hi"], s["polled"] = newest, now.timestamp()
                batch.cursor = progress()
            yield batch

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        """Every channel with its readers now. The sweep adds deletions of the last 30 days; older ones are
        found by sync(), which can resume.

        A sweep that reaches the budget raises Unfinished, and the next one goes on from there. A new process
        starts over."""
        problems: dict[str, str] = {}
        yield self._read_users(problems)
        listed = self._now()
        channels = self._list_channels()
        yield self._batch(listed, all_containers=frozenset(map(channel_id, channels)))
        for cid in sorted(channels, key=lambda c: not is_private(channels[c])):
            if self._now() - listed > RELIST_AFTER:
                listed = self._now()
                self._list_channels()
            channel = self._channels.get(cid)
            if channel:
                container, error = self.container(channel, listed)
                yield self._batch(listed, containers=[container])
                if error:
                    self._skip(error, f"the members of {cid}", problems)
        if sweep:
            yield from self._sweep_channels(problems)
        self._finish(problems)

    def _sweep_channels(self, problems: dict[str, str]) -> Iterator[SyncBatch]:
        current = self.current_channels()
        self._sweep = {c: at for c, at in self._sweep.items() if c in current}
        if not self._sweep:
            # In random order, so that a process that restarts often does not favour the same channels.
            self._sweep = dict.fromkeys(random.sample(sorted(current), len(current)))
        started, total = self._now(), len(self._sweep)
        oldest = time_ts(started - SWEEP_WINDOW)
        for cid in list(self._sweep):
            bottom = self._sweep[cid] or time_ts(self._now())
            state: Json = {}
            while float(bottom) > float(oldest):
                if self._now() - started >= self._budget:
                    problems["the sweep"] = f"{len(self._sweep)} of {total} channels left"
                    return
                try:
                    batch, bottom = self._read_page(cid, state, bottom, oldest)
                except FAILURES as e:
                    self._skip_channel(e, cid, problems)
                    break
                self._sweep[cid] = bottom
                batch.items = []
                yield batch
            # A channel that failed gets its next turn in the next sweep.
            del self._sweep[cid]
            if bad := state.get("bad"):
                problems[f"{len(bad)} messages or threads in {cid}"] = next(iter(bad.values()))

    # Socket Mode

    def listen(self, stop: threading.Event) -> Iterator[SyncBatch]:
        """Events as they happen. An event is acknowledged when the caller asks for the next batch, so one
        that was not applied comes again."""
        if not self._app_api:
            raise ValueError("Socket Mode needs the app-level token (xapp-...)")
        yield from self._start({})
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
            yield self._moved(event["old_channel_id"], event["new_channel_id"])
            with self._lock:
                self._checked.add(event["new_channel_id"])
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
        if channel not in self._checked:
            return      # it may be an excluded channel under a new id. sync() checks that, then reads it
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
            self._checked.discard(channel)
        return self._batch(self._now(), deleted_containers=[channel_id(channel)])

    def _moved(self, old: str, new: str) -> SyncBatch:
        """The new id with its former one, readable by nobody yet: whatever happens to the next request, an
        admin's exclusion of the old id already covers the new one."""
        with self._lock:
            known = self._channels.get(old, {})
        batch = self._removed(old)
        batch.containers = [self._hidden(new, known, batch.observed_at, formerly=channel_id(old))]
        return batch

    def _hidden(self, channel: str, known: Json, observed: datetime, **more: Any) -> Container:
        name = f"#{known.get('name') or channel}"
        return Container(channel_id(channel), "slack", channel_kind(known), name,
                         Acl("restricted", frozenset(), observed, complete=False), **more)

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
            yield self._batch(observed, containers=[self._hidden(channel, known, observed)])
            return
        if (found.get("is_im") or found.get("is_mpim")) and "mpim" not in self._types:
            return
        if found.get("is_member") is False:
            yield self._removed(channel)
            return
        if private:
            found = found | {"is_private": True}
        yield self._batch(observed, containers=[self.container(found, observed, without=without)[0]])
