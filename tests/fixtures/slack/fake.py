"""An in-memory Slack workspace behind the Web API, a fake socket, and a minimal store."""
from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl

import httpx

from indexer.connectors.slack import SlackConnector

TEAM = "T1"
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def person(uid, name, **changes):
    user = {"id": uid, "team_id": TEAM, "name": name.lower(), "deleted": False, "is_restricted": False,
            "is_ultra_restricted": False, "is_bot": False, "is_email_confirmed": True, "updated": 1,
            "profile": {"display_name": name, "email": f"{name.lower()}@example.com"}}
    return user | changes


def ts(at: datetime, micros: int = 100) -> str:
    return f"{int(at.timestamp())}.{micros:06d}"


class FakeSlack:
    def __init__(self):
        self.now = NOW
        self.waited = 0.0
        self.users = {u["id"]: u for u in [
            person("UBOT", "Indexer", is_bot=True), person("UASHA", "Asha"), person("UBEN", "Ben"),
            person("UGUS", "Gus", is_restricted=True),
            person("UEXT", "Eve", team_id="T2", is_stranger=False)]}
        self.channels, self.members, self.messages = {}, {}, {}
        self.calls = Counter()
        self.log = []
        self.fail = {}              # method, (method, channel) or (method, channel, ts) -> error code
        self.limit_once = set()     # methods that answer 429 one time
        self.limit_always = set()   # methods, or (method, channel), that answer 429 every time
        self.retry_after = 30
        self.page = 200
        self.sockets = []
        self.scopes = None          # the token's scopes, sent with every answer when set

    # Workspace

    def channel(self, cid, name, members=("UBOT",), private=False, **more):
        self.channels[cid] = {"id": cid, "name": name, "is_private": private, "is_im": False,
                              "is_mpim": False, "is_archived": False, "is_ext_shared": False,
                              "created": 1449252889 + len(self.channels), "creator": "UASHA"} | more
        self.members[cid] = list(members)
        self.messages[cid] = {}

    def post(self, cid, text, *, user="UASHA", ago=timedelta(hours=1), thread=None, micros=None, **more):
        stamp = ts(self.now - ago, micros or 100 + len(self.messages[cid]))
        message = {"type": "message", "user": user, "text": text, "ts": stamp} | more
        if thread:
            message["thread_ts"] = thread
        self.messages[cid][stamp] = message
        return stamp

    def change_id(self, old, new):
        for part in (self.channels, self.members, self.messages):
            part[new] = part.pop(old)
        self.channels[new] = self.channels[new] | {"id": new, "is_ext_shared": True}

    # Web API

    def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.removeprefix("/api/")
        p = dict(parse_qsl(request.content.decode()))
        self.calls[method] += 1
        self.log.append((method, p))
        cid = p.get("channel")
        if self.limit_once & {method} or self.limit_always & {method, (method, cid)}:
            self.limit_once.discard(method)
            return httpx.Response(429, headers={"Retry-After": str(self.retry_after)})
        if error := (self.fail.get((method, cid, p.get("ts"))) or self.fail.get((method, cid))
                     or self.fail.get(method)):
            answer = error if isinstance(error, dict) else {"error": error}
            return httpx.Response(200, json={"ok": False} | answer)
        expected = "xapp" if method == "apps.connections.open" else "xoxb"
        assert request.headers["Authorization"] == f"Bearer {expected}"
        if cid and cid not in self.channels:
            return httpx.Response(200, json={"ok": False, "error": "channel_not_found"})
        body = getattr(self, method.replace(".", "_"))(p)
        headers = {} if self.scopes is None else {"x-oauth-scopes": ",".join(self.scopes)}
        return httpx.Response(200, json={"ok": True} | json.loads(json.dumps(body)), headers=headers)

    def _paged(self, key, rows, p):
        start, size = int(p.get("cursor") or 0), min(int(p.get("limit", 100)), self.page)
        more = start + size < len(rows)
        return {key: rows[start:start + size], "has_more": more,
                "response_metadata": {"next_cursor": str(start + size) if more else ""}}

    def auth_test(self, p):
        return {"team_id": TEAM, "user_id": "UBOT", "url": "https://acme.slack.com/"}

    def apps_connections_open(self, p):
        return {"url": "wss://fake"}

    def users_list(self, p):
        return self._paged("members", list(self.users.values()), p)

    def users_info(self, p):
        return {"user": self.users[p["user"]]}

    def users_conversations(self, p):
        kinds = p["types"].split(",")

        def kind(c):
            return ("im" if c["is_im"] else "mpim" if c["is_mpim"]
                    else "private_channel" if c["is_private"] else "public_channel")
        return self._paged("channels", [c for c in self.channels.values()
                                        if "UBOT" in self.members[c["id"]] and kind(c) in kinds], p)

    def conversations_info(self, p):
        return {"channel": self.channels[p["channel"]] | {"is_member": "UBOT" in self.members[p["channel"]]}}

    def conversations_members(self, p):
        return self._paged("members", self.members[p["channel"]], p)

    def _threaded(self, cid, message):
        replies = [m for m in self.messages[cid].values()
                   if m.get("thread_ts") == message["ts"] != m["ts"]]
        if not replies:
            return message
        return message | {"thread_ts": message["ts"], "reply_count": len(replies),
                          "latest_reply": max(m["ts"] for m in replies)}

    def conversations_history(self, p):
        rows = [self._threaded(p["channel"], m) for m in self.messages[p["channel"]].values()
                if float(p.get("oldest", 0)) < float(m["ts"]) < float(p.get("latest", "inf"))
                and (m.get("thread_ts", m["ts"]) == m["ts"] or m.get("subtype") == "thread_broadcast")]
        return self._paged("messages", sorted(rows, key=lambda m: m["ts"], reverse=True), p)

    def conversations_replies(self, p):
        cid, root = p["channel"], p["ts"]
        rows = [self._threaded(cid, m) for m in self.messages[cid].values()
                if m["ts"] == root or m.get("thread_ts") == root]
        if not rows:
            return {"ok": False, "error": "thread_not_found"}
        return self._paged("messages", sorted(rows, key=lambda m: m["ts"]), p)

    # Time and connector

    def sleep(self, seconds):
        self.waited += seconds
        self.now += timedelta(seconds=seconds)

    def connector(self, sleep=None, **options):
        return SlackConnector("xoxb", httpx.Client(transport=httpx.MockTransport(self.handle)),
                              app_token="xapp", now=lambda: self.now, clock=lambda: self.now.timestamp(),
                              sleep=sleep or self.sleep, connect=lambda url: self.sockets.pop(0), **options)


class FakeSocket:
    """Delivers envelopes in order, then runs `then`."""

    def __init__(self, *envelopes, then=None):
        self.envelopes, self.then, self.acks = list(envelopes), then, []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def recv(self, timeout=None):
        if not self.envelopes:
            if self.then:
                self.then()
            raise TimeoutError
        envelope = self.envelopes.pop(0)
        if isinstance(envelope, Exception):
            raise envelope
        return json.dumps(envelope)

    def send(self, text):
        self.acks.append(json.loads(text)["envelope_id"])


class Mirror:
    """The parts of the store's contract that a connector relies on."""

    def __init__(self):
        self.containers, self.items, self.people, self.seen, self.cursor = {}, {}, {}, {}, None
        self.former = {}            # container id -> the id it had before
        self.lives = Counter()

    def apply(self, batch):
        at = batch.observed_at
        doomed = set(batch.deleted_containers)
        if batch.all_containers is not None:
            doomed |= self.containers.keys() - batch.all_containers
        for cid in doomed:
            self.containers.pop(cid, None)
            self.items = {k: i for k, i in self.items.items() if i.container_id != cid}
            self.seen[cid] = at
        for p in batch.principals:
            self.people[p.id] = p
        for c in batch.containers:
            if c.formerly:
                self.former[c.id] = c.formerly
            if at >= self.seen.get(c.id, at):
                self.lives[c.id] += c.id not in self.containers
                self.containers[c.id], self.seen[c.id] = c, at
        for item in batch.items:
            if item.container_id in self.containers and at >= self.seen.get(item.id, at):
                self.items[item.id], self.seen[item.id] = item, at
        gone = set(batch.deleted_items)
        for s in batch.scans:
            for i in self.items.values():
                counts = i.thread_id == s.thread_id if s.thread_id else i.thread_id in (None, i.id)
                if (i.container_id == s.container_id and counts and i.id not in s.ids
                        and self.seen[i.id] <= at and (s.after is None or s.after <= i.created_at)
                        and (s.before is None or i.created_at < s.before)):
                    gone.add(i.id)
        for i in gone:
            self.items.pop(i, None)
            self.seen[i] = max(at, self.seen.get(i, at))
        if batch.cursor is not None:
            self.cursor = batch.cursor

    def incarnation(self, cid):
        return self.lives[cid] if cid in self.containers else None

    def reply_threads(self, cid):
        return {i.thread_id for i in self.items.values()
                if i.container_id == cid and i.thread_id not in (None, i.id)}

    def sync(self, connector):
        return connector.sync(self.cursor, self.incarnation, self.reply_threads)

    def try_run(self, batches):
        """Like run, but returns the error that ended it."""
        try:
            self.run(batches)
        except RuntimeError as e:
            return str(e)
        return None

    def run(self, batches):
        """Apply each batch before asking for the next, as sync.py does."""
        done = []
        for batch in batches:
            self.apply(batch)
            done.append(batch)
        return done

    def readers(self, cid):
        container = self.containers.get(f"slack:channel:{cid}")
        if container is None or not container.acl.complete:
            return set()
        names = {p for p in container.acl.principals if p in self.people}
        if container.acl.mode == "members":
            names |= {p.id for p in self.people.values() if p.is_member}
        return {p.removeprefix("slack:user:") for p in names if self.people[p].active} - {"UBOT"}

    def bodies(self):
        return sorted(i.body for i in self.items.values())
