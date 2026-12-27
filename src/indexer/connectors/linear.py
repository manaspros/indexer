"""Linear, over its GraphQL API. The key sees what its owner sees: use one that is in every team to index.

Who may read what:
- Public team: every member of the workspace, plus the guests who belong to the team.
- Private team: its members. "restricted" teams, which sit inside a private team, are treated the same: the
  docs do not say whether members of the outer team can read them before joining, and unknown means no access.
- Shared issue: a container of its own, for its team plus the people it is shared with. They may not see the
  project, team or cycle, so those are left out, and documents on the issue stay with the team. While the
  list of shares cannot be read, nobody reads these issues, but they are kept.
- Project: anyone who belongs to one of its teams, and every member if one is public. Issues stay with their
  own team. Non-public teams are never named, and totals, progress and generated summaries, which count
  private issues, are never requested.

Not indexed:
- Uploaded files. Linear checks workspace membership for them, not the team, so an upload in a private team
  has wider readers than its issue and no reader list of its own. Links to uploads are not recorded either.
- Archived project updates.
- Personal documents, those of initiatives, cycles and releases, and any whose place is not recognised.
- Project history. ProjectHistory.entries is a JSONObject that the public schema does not describe.

Emails count as verified: Linear signs people in through a link sent to the address, Google, or the
customer's identity provider, and an address changes only once both the old and new one confirm.
The API has no such flag.

Deactivated people are listed as inactive. Someone Linear stops listing at all leaves every team and share at
the next check, but keeps what all members can open until the store's age limit for account records (a day).

A sweep deletes what is no longer in its place, and a sync must bring back whatever is still somewhere. For
documents and project updates the cursor remembers every place. For issues there are too many, so this
relies on moving, trashing and restoring one to advance its updatedAt, as "meaningful" changes should.
A list that fails deletes nothing, and holds up no deletion that does not depend on it.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..models import Acl, Change, Container, Item, Link, Principal, Scan, SyncBatch
from .http import Api, HttpError, Outlasted, RateLimited, code, unfinished
from .markdown import visible_markdown, visible_title

log = logging.getLogger(__name__)

OVERLAP = 600       # seconds read again on each sync, for clock differences and late updates
WORKSPACE = "linear:workspace"
STREAMS = ("projects", "issues", "updates", "documents")
PAGE = "pageInfo { hasNextPage endCursor }"
COMMENT = "id body createdAt updatedAt url parentId user { id }"
HISTORY = ("createdAt actorId fromStateId toStateId fromState { name } toState { name } "
           "fromAssigneeId toAssigneeId")
RELATION = "type relatedIssue { id }"
DOCUMENT = ("id trashed isWorkspaceLevel team { id } project { id } "
            "issue { id updatedAt trashed team { id } } "
            "personalUser { id } initiative { id } cycle { id } release { id }")


def _query_texts(text: str) -> dict[str, str]:
    """Split on blank lines, fill in the words in capitals, and name each query by its first word."""
    shared = {"PAGE": PAGE, "COMMENT": COMMENT, "HISTORY": HISTORY, "RELATION": RELATION,
              "DOCUMENT": DOCUMENT, "ISSUE": "id identifier trashed team { id }"}
    text = re.sub(rf"\b({'|'.join(shared)})\b", lambda m: shared[m[0]], text)
    return {q.split("(")[0].split()[1]: q for q in text.strip().split("\n\n")}


# Page sizes keep each query under 10,000 complexity points. A list inside an item that does not fit
# is read to the end with _MORE.
QUERIES = _query_texts("""
query Users($after: String) {
  users(first: 250, after: $after, includeDisabled: true) {
    nodes { id name displayName email active guest app } PAGE } }

query Teams($after: String) {
  teams(first: 250, after: $after) { nodes { id name visibility } PAGE } }

query ProjectTeams($after: String) {
  projects(first: 250, after: $after, includeArchived: true) {
    nodes { id name url trashed teams(first: 20) { nodes { id } PAGE } } PAGE } }

query SharedIssues($after: String) {
  issues(first: 50, after: $after, includeArchived: true, filter: {hasSharedUsers: {eq: true}}) {
    nodes { id identifier url trashed team { id }
      sharedAccess { isShared sharedWithCount sharedWithUsers { id active } } } PAGE } }

query Issues($after: String, $filter: IssueFilter) {
  issues(first: 60, after: $after, filter: $filter, includeArchived: true, orderBy: updatedAt) {
    nodes { id identifier title description url createdAt updatedAt archivedAt trashed dueDate priorityLabel
      state { name } team { id } assignee { id } creator { id } parent { id } project { id name }
      labels(first: 10) { nodes { name } PAGE }
      comments(first: 10, includeArchived: true) { nodes { COMMENT } PAGE }
      history(first: 15) { nodes { HISTORY } PAGE }
      attachments(first: 5) { nodes { url } PAGE }
      relations(first: 5) { nodes { RELATION } PAGE } } PAGE } }

query Projects($after: String, $filter: ProjectFilter) {
  projects(first: 50, after: $after, filter: $filter, includeArchived: true, orderBy: updatedAt) {
    nodes { id name description content url createdAt updatedAt archivedAt trashed targetDate
      status { name } lead { id } creator { id }
      comments(first: 20, includeArchived: true) { nodes { COMMENT } PAGE } } PAGE } }

query Updates($after: String, $filter: ProjectUpdateFilter) {
  projectUpdates(first: 50, after: $after, filter: $filter, includeArchived: true, orderBy: updatedAt) {
    nodes { id body url health createdAt updatedAt archivedAt user { id } project { id name }
      comments(first: 20, includeArchived: true) { nodes { COMMENT } PAGE } } PAGE } }

query Documents($after: String, $filter: DocumentFilter) {
  documents(first: 50, after: $after, filter: $filter, includeArchived: true, orderBy: updatedAt) {
    nodes { DOCUMENT title content url createdAt updatedAt archivedAt creator { id }
      comments(first: 20, includeArchived: true) { nodes { COMMENT } PAGE } } PAGE } }

query Comments($after: String, $filter: CommentFilter) {
  comments(first: 100, after: $after, filter: $filter, includeArchived: true, orderBy: updatedAt) {
    nodes { COMMENT issue { ISSUE } project { id name } projectUpdate { id project { id name } }
      documentContent { issue { ISSUE } project { id name } document { id title } } } PAGE } }

query ListIssues($after: String) {
  issues(first: 250, after: $after, includeArchived: true) { nodes { id trashed team { id } } PAGE } }

query ListUpdates($after: String) {
  projectUpdates(first: 250, after: $after, includeArchived: true) {
    nodes { id updatedAt archivedAt project { id } } PAGE } }

query ListDocuments($after: String) {
  documents(first: 250, after: $after, includeArchived: true) {
    nodes { DOCUMENT updatedAt parentDocument { id } } PAGE } }

query ListComments($after: String) {
  comments(first: 250, after: $after, includeArchived: true) {
    nodes { id issue { ISSUE } project { id } projectUpdate { id }
      documentContent { issue { ISSUE } project { id } document { id } } } PAGE } }
""")

# The ids of each page of these, to find the record that spoils it.
QUERIES |= {f"{name}Ids": f"{QUERIES[name][:QUERIES[name].index('nodes {')]}nodes {{ id }} {PAGE} }} }}"
            .replace(f"query {name}", f"query {name}Ids")
            for name in ("Issues", "Projects", "Updates", "Documents", "Comments")}

# The rest of one list inside an object: (query name, root field, selection).
_MORE = {
    "members": ("TeamMembers", "team", "id"),
    "teams": ("ProjectTeamsRest", "project", "id"),
    "labels": ("IssueLabels", "issue", "name"),
    "history": ("IssueHistory", "issue", HISTORY),
    "attachments": ("IssueAttachments", "issue", "url"),
    "relations": ("IssueRelations", "issue", RELATION),
}


class GraphQLError(HttpError):
    """The answer had an `errors` entry. Any data beside it is ignored, since it may be partial."""


@dataclass
class _Listing:
    """What the key can see now."""
    began: datetime
    visibility: dict[str, str] = field(default_factory=dict)        # team id: public, private, restricted
    projects: set[str] = field(default_factory=set)
    shared: set[str] = field(default_factory=set)                   # issue ids
    failures: list[tuple[str, HttpError]] = field(default_factory=list)     # parts that could not be read
    all_projects: bool = True
    all_shared: bool = True

    def containers(self) -> set[str]:
        return ({WORKSPACE} | {_team(t) for t in self.visibility} | {_project(p) for p in self.projects}
                | {_own(i) for i in self.shared})

    def issue_container(self, issue_id: str, team_id: str) -> str | None:
        return _own(issue_id) if issue_id in self.shared else self.team_container(team_id)

    def team_container(self, team_id: str) -> str | None:
        return _team(team_id) if team_id in self.visibility else None

    def project_container(self, project_id: str) -> str | None:
        return _project(project_id) if project_id in self.projects else None

    def update_container(self, update: dict[str, Any]) -> str | None:
        return None if update["archivedAt"] else self.project_container(update["project"]["id"])

    def document_container(self, doc: dict[str, Any]) -> str | None:
        parents = [k for k in ("team", "project", "issue", "personalUser", "initiative", "cycle", "release")
                   if doc[k]]
        if doc["isWorkspaceLevel"]:
            parents.append("workspace")
        if doc["trashed"] or (doc["issue"] or {}).get("trashed"):
            return None
        match parents:
            case ["team"]:
                return self.team_container(doc["team"]["id"])
            case ["project"]:
                return self.project_container(doc["project"]["id"])
            case ["issue"]:
                return self.team_container(doc["issue"]["team"]["id"])
            case ["workspace"]:
                return WORKSPACE
        return None


@dataclass
class _Places:
    """Where every project update and document is now, by item id. Few enough to list on each sync."""
    container: dict[str, str] = field(default_factory=dict)
    # The latest change to it or to what it sits in, whose move it follows without being changed itself.
    touched: dict[str, datetime] = field(default_factory=dict)
    unknown: set[str] = field(default_factory=set)      # id prefixes of the kinds that could not be listed


class _Known:
    """The containers last sent, with their readers. Runs share it, so it is replaced and never changed."""
    def __init__(self) -> None:
        self.containers: dict[str, Container] = {}


class LinearConnector:
    source = "linear"

    def __init__(self, token: str | Callable[[], str], client: httpx.Client | None = None, *,
                 now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        def auth() -> dict[str, str]:
            key = token() if callable(token) else token
            return {"Authorization": key if key.startswith("lin_api_") else f"Bearer {key}"}

        client = client or httpx.Client(timeout=30)
        # A sweep reads many pages, so it must not hold up the light check either.
        self._content, self._sweeps, self._checks = (
            Api("https://api.linear.app", auth, client=client, now=now, sleep=sleep, limited=_limited,
                reserve=reserve) for reserve in (0.1, 0.1, 0.0))
        self._known = _Known()

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        return _Run(self._content, self._known).sync(cursor, incarnation)

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        return _Run(self._sweeps if sweep else self._checks, self._known).access(sweep)


class _Run:
    """One call of sync or access. Others may be in progress.

    The cursor holds: `since`, where the next sync starts; `started`, when the current one did; `jobs`, the
    lists still to read, with the page reached; `containers`, the incarnation each one was read under;
    `shared`, the issues that have a container of their own; `places`, the updates and documents read or
    about to be, by container; and `failed`, the lists and records to try again next time.
    """

    def __init__(self, api: Api, known: _Known) -> None:
        self.api, self.now, self.known = api, api.now, known
        self.failures: list[tuple[str, HttpError]] = []     # content that could not be read

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        started = self.now()
        state = json.loads(cursor) if cursor else {
            "since": None, "started": started, "containers": {}, "shared": [], "places": {},
            "jobs": [{"stream": stream, "filter": None, "after": None} for stream in STREAMS]}
        listing = _Listing(self._at())
        yield from self._listing(listing, state["containers"])
        if not listing.all_shared:      # the others stay where they are
            listing.shared |= {i for i in state["shared"] if incarnation(_own(i)) is not None}
        incarnations = {c: incarnation(c) for c in listing.containers()}
        observed, places = self._at(), self._places(listing, self.failures, state["places"])
        moved = self._plan(state, listing, places, started, incarnations, first=cursor is None)
        yield SyncBatch("linear", observed, json.dumps(state), scans=moved)

        restarted = False
        while state["jobs"]:
            job = state["jobs"][0]
            observed = self._at()
            try:
                page = self._readable_page(job, state)
            except HttpError as e:
                refused = isinstance(e, GraphQLError) or e.status == 400
                # Linear sends a rate limit as 400 too, and that says nothing about the page cursor.
                if job["after"] and not restarted and refused and not isinstance(e, RateLimited):
                    log.warning("linear: page cursor for %s refused, reading the list again", job["stream"])
                    job["after"], restarted = None, True
                    continue
                self._failed(self.failures, job["stream"], e)
                self._put_aside(state, state["jobs"].pop(0))
                restarted = False
                if not state["jobs"]:
                    state["since"] = state["started"] - OVERLAP
                continue
            batch = SyncBatch("linear", observed)
            for node in page["nodes"]:
                part = SyncBatch("linear", observed)
                try:
                    if job["stream"] == "comments":
                        self._add_comment(part, node, listing, places)
                    else:
                        getattr(self, "_add_" + job["stream"])(part, node, listing)
                except (HttpError, KeyError, TypeError, ValueError, AttributeError) as e:
                    if not isinstance(e, HttpError):
                        e = HttpError(type(e).__name__, 200)
                    self._skip(state, job["stream"], node["id"], e)
                    continue
                for name in ("items", "links", "changes", "deleted_items", "scans"):
                    getattr(batch, name).extend(getattr(part, name))
            if page["pageInfo"]["hasNextPage"]:
                job["after"] = page["pageInfo"]["endCursor"]
            else:
                state["jobs"].pop(0)
                restarted = False
                if not state["jobs"]:
                    state["since"] = state["started"] - OVERLAP
            batch.cursor = json.dumps(state)
            yield batch
        yield SyncBatch("linear", self._at(), json.dumps(state))
        if self.failures:
            raise unfinished(self.failures)

    def _readable_page(self, job: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """The next page of a list, without the records that cannot be read. Those are put aside."""
        stream = job["stream"].title()
        try:
            return self._page(stream, job["after"], job["filter"])
        except HttpError as e:
            if isinstance(e, RateLimited) or e.status == 401:
                raise
        ids = self._page(stream + "Ids", job["after"], job["filter"])      # raises if the fault is elsewhere
        if not ids["nodes"]:
            return ids

        def read(part: list[str]) -> dict[str, dict[str, Any]]:
            return {n["id"]: n for n in self._page(stream, None, {"id": {"in": part}})["nodes"]}

        found, bad = self.api.split([n["id"] for n in ids["nodes"]], read, self._alive)
        for id in bad:
            self._skip(state, job["stream"], id, GraphQLError("refused", 200))
        return {"nodes": [found[n["id"]] for n in ids["nodes"] if n["id"] in found],
                "pageInfo": ids["pageInfo"]}

    def _skip(self, state: dict[str, Any], stream: str, id: str, error: HttpError) -> None:
        self._failed(self.failures, f"{stream} {id}", error)
        self._put_aside(state, {"stream": stream, "filter": {"id": {"in": [id]}}, "after": None})

    def _put_aside(self, state: dict[str, Any], job: dict[str, Any]) -> None:
        if _since(job):
            job["after"] = None     # a short list, so start it again. The first import goes on where it was.
        state["failed"] = _merged([*state.get("failed", ()), job])

    def _alive(self, error: HttpError) -> None:
        """Raise the error if Linear as a whole is down, rather than fail at everything one by one."""
        try:
            self._query("query Alive($after: String) { teams(first: 1, after: $after) { nodes { id } } }", {})
        except HttpError:
            raise error from None

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        listing = _Listing(self._at())
        try:
            yield from self._listing(listing)
        except HttpError as e:
            self._failed(listing.failures, "teams", e)
        if sweep:       # of the containers that could be listed
            yield self._sweep(listing)
        if listing.failures:
            raise unfinished(listing.failures)

    # Containers and readers

    def _listing(self, out: _Listing, before: Iterable[str] = ()) -> Iterator[SyncBatch]:
        """Every container with its readers. The last batch deletes the containers that are gone.

        before: those that an earlier run stored, for when this process has not listed any yet.

        Everything is stamped with the time the listing began. The readers of projects and shared issues
        follow from the teams read first: a later stamp could overrule what a newer run has already closed.
        """
        known = dict.fromkeys(before) | self.known.containers
        sent: list[Container] = []
        batch, readable = self._batch(out), set()
        batch.containers.append(Container(WORKSPACE, "linear", "workspace", "Linear workspace",
                                          Acl("members", frozenset(), out.began)))
        try:
            for team in self._all("Teams"):
                out.visibility[team["id"]] = team["visibility"]
                group = _group(team["id"])
                batch.principals.append(Principal(group, "linear", "group", f"Members of {team['name']}"))
                try:
                    batch.members[group] = [_user(m["id"]) for m in self._rest(team["id"], "members", None)]
                    readable.add(team["id"])
                except HttpError as e:
                    self._failed(out.failures, f"members of team {team['id']}", e)
                    batch.members[group] = None
                batch.containers.append(Container(
                    _team(team["id"]), "linear", "team", team["name"],
                    self._acl(out, [team["id"]], complete=team["id"] in readable)))
        except HttpError:
            yield batch     # what is settled so far; everything else builds on the full list of teams
            raise
        try:
            batch.principals += [_person(u) for u in self._all("Users")]
        except HttpError as e:
            self._failed(out.failures, "people", e)
        sent += batch.containers
        yield batch

        batch = self._batch(out)
        try:
            for project in self._all("ProjectTeams"):
                if project["trashed"]:
                    continue
                rows, complete = project["teams"]["nodes"], True
                try:
                    rows = self._whole(project, "teams")
                except HttpError as e:
                    self._failed(out.failures, f"teams of project {project['id']}", e)
                    complete = False
                teams = [t["id"] for t in rows]
                out.projects.add(project["id"])
                batch.containers.append(Container(_project(project["id"]), "linear", "project",
                                                  project["name"], self._acl(out, teams, complete=complete),
                                                  project["url"], self._parents(out, teams)))
        except HttpError as e:
            self._failed(out.failures, "projects", e)
            self._failed(self.failures, "projects", e)      # their content waits as well
            out.all_projects = False
        sent += batch.containers
        yield batch

        batch = self._batch(out)
        try:
            for issue in self._all("SharedIssues"):
                access, team_id = issue["sharedAccess"], issue["team"]["id"]
                if issue["trashed"] or team_id not in out.visibility:
                    continue
                users = access["sharedWithUsers"]
                acl = self._acl(out, [team_id], [_user(u["id"]) for u in users if u["active"]],
                                team_id in readable and len(users) == access["sharedWithCount"])
                batch.containers.append(Container(_own(issue["id"]), "linear", "shared_issue",
                                                  issue["identifier"], acl, issue["url"],
                                                  self._parents(out, [team_id])))
                out.shared.add(issue["id"])
        except HttpError as e:
            self._failed(out.failures, "shared issues", e)
            out.all_shared = False
            # No other share can be confirmed, so nobody reads those until one can.
            closed = Acl("restricted", frozenset(), out.began, complete=False)
            batch.containers += [
                replace(c or Container(id, "linear", "shared_issue", "Shared issue", closed), acl=closed)
                for id, c in known.items() if id.startswith(_own("")) and id not in out.containers()]
        sent += batch.containers
        there = {c.id: c for c in sent}
        if out.all_projects and out.all_shared:
            batch.all_containers = frozenset(there)
        else:       # only what belongs to a list we read can be called gone
            unread = (*([] if out.all_projects else [_project("")]), *([] if out.all_shared else [_own("")]))
            missing = {id: c for id, c in known.items() if id not in there}
            batch.deleted_containers = [id for id, c in missing.items() if not id.startswith(unread)
                                        and (c is None or c.acl.observed_at <= out.began)]
            there |= {id: c for id, c in missing.items() if c and id.startswith(unread)}
        self.known.containers = there
        yield batch

    def _batch(self, listing: _Listing) -> SyncBatch:
        return SyncBatch("linear", listing.began)

    def _failed(self, failures: list[tuple[str, HttpError]], what: str, error: HttpError) -> None:
        """Note it and carry on, unless every other request would fail as well."""
        if error.status == 401 or isinstance(error, RateLimited) and not isinstance(error, Outlasted):
            raise error
        if error.status is None or error.status >= 500:
            self._alive(error)
        log.warning("Linear: could not read %s%s", what, code(error))
        failures.append((what, error))

    def _parents(self, listing: _Listing, teams: list[str]) -> frozenset[str]:
        """The teams it takes its readers from. When the admin excludes all of these, it is excluded too, so
        a team we cannot see, which adds no readers, must not be named: it would keep the rest open."""
        return frozenset(_team(t) for t in teams if t in listing.visibility)

    def _acl(self, listing: _Listing, teams: list[str], users: list[str] | None = None,
             complete: bool = True) -> Acl:
        teams = [t for t in teams if t in listing.visibility]
        public = any(listing.visibility[t] == "public" for t in teams)
        readers = frozenset([_group(t) for t in teams] + (users or []))
        return Acl("members" if public else "restricted", readers, listing.began, complete)

    def _places(self, listing: _Listing, failures: list[tuple[str, HttpError]],
                last: dict[str, list[str]]) -> _Places:
        """last: the places the previous sync found, which stand for a list that cannot be read now."""
        out = _Places()

        def rows(query: str, what: str, prefix: str) -> list[dict[str, Any]]:
            try:
                return list(self._all(query))
            except HttpError as e:
                self._failed(failures, what, e)
                out.unknown.add(prefix)
                there = listing.containers()
                out.container.update((item, c) for c, items in last.items() if c in there
                                     for item in items if item.startswith(prefix))
                return []

        for update in rows("ListUpdates", "the list of project updates", _update("")):
            if container := listing.update_container(update):
                out.container[_update(update["id"])] = container
                out.touched[_update(update["id"])] = _time(update["updatedAt"])
        docs = {d["id"]: d for d in rows("ListDocuments", "the list of documents", _document(""))}
        for doc in docs.values():
            if not (container := listing.document_container(doc)):
                continue
            times, seen, above = [doc["issue"]["updatedAt"]] if doc["issue"] else [], set(), doc
            while above and above["id"] not in seen:
                seen.add(above["id"])
                times.append(above["updatedAt"])
                above = docs.get((above["parentDocument"] or {}).get("id"))
            out.container[_document(doc["id"])] = container
            out.touched[_document(doc["id"])] = max(map(_time, times))
        return out

    def _plan(self, state: dict[str, Any], now: _Listing, places: _Places, started: float,
              incarnations: dict[str, int | None], first: bool) -> list[Scan]:
        """Add the lists this sync must read to those an interrupted one left.

        Returns scans that empty the threads of updates and documents that left their container.
        """
        def add(stream: str, filter: dict[str, Any] | None) -> None:
            state["jobs"].append({"stream": stream, "filter": filter, "after": None})

        def add_ids(stream: str, ids: Iterable[str], of: str = "") -> None:
            ids = sorted(ids)
            for i in range(0, len(ids), 50):
                wanted = {"id": {"in": ids[i:i + 50]}}
                add(stream, {of: wanted} if of else wanted)

        # Containers whose content the store lacks: new ones, and those deleted and stored again since.
        empty = {c for c, n in incarnations.items() if n is None or state["containers"].get(c) != n}
        old = {item: c for c, ids in state["places"].items() for item in ids}
        reread = {i for i, c in places.container.items() if c in empty or old.get(i) != c}
        if not state["jobs"]:
            state["started"] = started
            since = datetime.fromtimestamp(state["since"], UTC)
            for stream in ("projects", "issues", "comments"):
                add(stream, {"updatedAt": {"gte": since.isoformat()}})
            state["jobs"] = _merged([*state.pop("failed", ()), *state["jobs"]])
            reread |= {i for i, at in places.touched.items() if at >= since}
        if not first:       # the first sync reads everything, and comments come with their parents
            add_ids("issues", [t for t in now.visibility if _team(t) in empty], of="team")
            add_ids("projects", [p for p in now.projects if _project(p) in empty])
            add_ids("issues", {i for i in now.shared if _own(i) in empty} | set(state["shared"]) - now.shared)
            for stream, prefix in (("updates", _update("")), ("documents", _document(""))):
                add_ids(stream, [i.removeprefix(prefix) for i in reread if i.startswith(prefix)])

        state["containers"], state["shared"] = incarnations, sorted(now.shared)
        # What was in a project we could not list is remembered, so that it can still be missed later.
        state["places"] = {} if now.all_projects else {
            c: ids for c, ids in state["places"].items()
            if c.startswith(_project("")) and c not in incarnations}
        for item, container in places.container.items():
            state["places"].setdefault(container, []).append(item)
        return [Scan(c, frozenset(), thread_id=item) for item, c in old.items()
                if c in incarnations and places.container.get(item) != c]

    def _sweep(self, listing: _Listing) -> SyncBatch:
        """Every item id in the containers that were listed, so the store can drop what was deleted. A kind
        that cannot be listed is left alone, and so are the comments on it."""
        batch = SyncBatch("linear", self._at())
        found: dict[str, set[str]] = {c: set() for c in listing.containers()}
        homes: dict[str, list[str]] = {}
        for project_id in listing.projects:
            homes[_project_item(project_id)] = [_project(project_id)]
        places = self._places(listing, listing.failures, {})
        unknown = set(places.unknown)

        def rows(query: str, what: str, prefix: str) -> list[dict[str, Any]]:
            try:
                return list(self._all(query))
            except HttpError as e:
                self._failed(listing.failures, what, e)
                unknown.add(prefix)
                return []

        def homes_of(issue: dict[str, Any]) -> list[str]:
            # A shared issue may still be with its team until the next sync moves it.
            team = issue["team"]["id"]
            places = {listing.team_container(team), listing.issue_container(issue["id"], team)}
            return [] if issue["trashed"] else [c for c in places if c]

        for issue in rows("ListIssues", "the list of issues", _issue("")):
            homes[_issue(issue["id"])] = homes_of(issue)
        homes |= {item: [c] for item, c in places.container.items()}
        for item, containers in homes.items():
            for container in containers:
                found[container].add(item)
        unlisted = tuple(unknown)
        for comment in rows("ListComments", "the list of comments", _comment("")):
            if not (parent := _comment_parent(comment)):
                continue
            thread, about, _ = parent
            containers = homes.get(thread, ())
            if thread.startswith(unlisted):     # it may be anywhere, unless it says where
                containers = homes_of(about) if thread.startswith(_issue("")) else found
            for container in containers:
                found[container].add(_comment(comment["id"]))
        kinds = {_issue(""), _comment(""), _document(""), _update(""), _project_item("")}
        batch.scans = [Scan(c, frozenset(i for i in ids if i.startswith(kind)), include_replies=True,
                            id_prefix=kind)
                       for c, ids in found.items() for kind in sorted(kinds - unknown)]
        return batch

    # Content. A parent brings its comments, because moving it does not touch them.

    def _add_issues(self, batch: SyncBatch, node: dict[str, Any], listing: _Listing) -> None:
        item_id, container = _issue(node["id"]), listing.issue_container(node["id"], node["team"]["id"])
        comments = self._whole(node, "comments")
        if not container or node["trashed"]:
            batch.deleted_items += [item_id, *(_comment(c["id"]) for c in comments)]
            if container:
                batch.scans.append(Scan(container, frozenset(), thread_id=item_id))
            return
        shared = container == _own(node["id"])
        assignee, project = node["assignee"], node["project"]
        urls = [a["url"] for a in self._whole(node, "attachments")]
        properties = {
            "key": node["identifier"],
            "assignee": assignee and _user(assignee["id"]),
            "due_date": node["dueDate"],
            "priority": node["priorityLabel"],
            "labels": [x["name"] for x in self._whole(node, "labels")],
            "project": project and not shared and project["name"],
            "linked_urls": [u for u in urls if urlsplit(u).hostname != "uploads.linear.app"],
            "archived": bool(node["archivedAt"]),
        }
        batch.items.append(self._item(node, item_id, container, "issue", node["title"], node["description"],
                                      node["creator"], node["state"]["name"], properties))
        if assignee:
            _link(batch, item_id, "assigned_to", _user(assignee["id"]))
        if project:
            _link(batch, item_id, "part_of", _project_item(project["id"]))
        if node["parent"]:
            _link(batch, item_id, "part_of", _issue(node["parent"]["id"]))
        for relation in self._whole(node, "relations"):
            if rel := {"blocks": "blocks", "duplicate": "duplicates"}.get(relation["type"]):
                _link(batch, item_id, rel, _issue(relation["relatedIssue"]["id"]))
        for entry in self._whole(node, "history"):
            batch.changes += _changes(item_id, entry)
        self._add_replies(batch, comments, item_id, container, node["identifier"])
        batch.scans.append(Scan(container, frozenset([item_id, *(_comment(c["id"]) for c in comments)]),
                                thread_id=item_id))

    def _add_projects(self, batch: SyncBatch, node: dict[str, Any], listing: _Listing) -> None:
        container = listing.project_container(node["id"])
        if not container or node["trashed"]:
            return      # its container is deleted, or arrives with the next sync
        item_id = _project_item(node["id"])
        body = "\n\n".join(filter(None, [node["description"], node["content"]]))
        lead = node["lead"]
        batch.items.append(self._item(
            node, item_id, container, "project", node["name"], body, node["creator"], node["status"]["name"],
            {"lead": lead and _user(lead["id"]), "due_date": node["targetDate"],
             "archived": bool(node["archivedAt"])}))
        if lead:
            _link(batch, item_id, "led_by", _user(lead["id"]))
        comments = self._whole(node, "comments", "ProjectComments", "project")
        self._add_replies(batch, comments, item_id, container, node["name"])

    def _add_updates(self, batch: SyncBatch, node: dict[str, Any], listing: _Listing) -> None:
        project, item_id, container = node["project"], _update(node["id"]), listing.update_container(node)
        comments = self._whole(node, "comments", "UpdateComments", "projectUpdate")
        if not container and not node["archivedAt"] and not listing.all_projects:
            return      # its project may be one we could not list
        if not container:
            batch.deleted_items += [item_id, *(_comment(c["id"]) for c in comments)]
            return
        name = project["name"]
        batch.items.append(self._item(node, item_id, container, "project_update", f"Update on {name}",
                                      node["body"], node["user"], node["health"], {"project": name}))
        _link(batch, item_id, "part_of", _project_item(project["id"]))
        self._add_replies(batch, comments, item_id, container, f"update on {name}")

    def _add_documents(self, batch: SyncBatch, node: dict[str, Any], listing: _Listing) -> None:
        item_id, container = _document(node["id"]), listing.document_container(node)
        comments = self._whole(node, "comments", "DocumentComments", "document")
        if not container and node["project"] and not node["trashed"] and not listing.all_projects:
            return      # its project may be one we could not list
        if not container:
            batch.deleted_items += [item_id, *(_comment(c["id"]) for c in comments)]
            return
        title = node["title"] or "Untitled document"
        batch.items.append(self._item(node, item_id, container, "document", title, node["content"],
                                      node["creator"], None, {"archived": bool(node["archivedAt"])}))
        if node["project"]:
            _link(batch, item_id, "part_of", _project_item(node["project"]["id"]))
        if node["issue"]:
            _link(batch, item_id, "part_of", _issue(node["issue"]["id"]))
        self._add_replies(batch, comments, item_id, container, title)

    def _add_comment(self, batch: SyncBatch, node: dict[str, Any], listing: _Listing,
                     places: _Places) -> None:
        if not (parent := _comment_parent(node)):
            return
        thread, about, name = parent
        if thread.startswith(_issue("")):
            if about["trashed"]:
                return
            container = listing.issue_container(about["id"], about["team"]["id"])
        elif thread.startswith(_project_item("")):
            container = listing.project_container(about["id"])
        else:
            container = places.container.get(thread)
        if container:
            self._add_replies(batch, [node], thread, container, name)

    def _add_replies(self, batch: SyncBatch, comments: list[dict[str, Any]], thread: str, container: str,
                     name: str) -> None:
        for c in comments:
            parent = c["parentId"] and _comment(c["parentId"])
            batch.items.append(self._item(c, _comment(c["id"]), container, "comment", f"Comment on {name}",
                                          c["body"], c["user"], None, {"reply_to": parent}, thread))

    def _item(self, node: dict[str, Any], item_id: str, container: str, kind: str, title: str,
              body: str | None, author: dict[str, Any] | None, status: str | None, properties: dict[str, Any],
              thread: str | None = None) -> Item:
        (title, title_cut), (body, cut) = visible_title(title), visible_markdown(body or "")
        properties = properties | {"truncated": cut or title_cut}
        return Item(item_id, "linear", container, kind, title, body, _time(node["createdAt"]),
                    _time(node["updatedAt"]), author and _user(author["id"]), node["url"], thread or item_id,
                    status, {k: v for k, v in properties.items() if v})

    # Requests

    def _at(self) -> datetime:
        return datetime.fromtimestamp(self.now(), UTC)

    def _query(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        name = query[6:query.index("(")]
        answer = self.api.post("/graphql", {"query": query, "variables": variables}).json()
        if errors := answer.get("errors"):
            raise GraphQLError(f"Linear refused {name}: {', '.join(sorted(_codes(errors)))}", 200)
        return answer["data"]

    def _page(self, name: str, after: str | None, filter: dict[str, Any] | None = None) -> dict[str, Any]:
        variables: dict[str, Any] = {"after": after}
        if filter:
            variables["filter"] = filter
        return next(iter(self._query(QUERIES[name], variables).values()))

    def _all(self, name: str) -> Iterator[dict[str, Any]]:
        after = None
        while True:
            page = self._page(name, after)
            yield from page["nodes"]
            if not page["pageInfo"]["hasNextPage"]:
                return
            after = page["pageInfo"]["endCursor"]

    def _whole(self, node: dict[str, Any], name: str, query: str = "IssueComments",
               root: str = "issue") -> list[dict[str, Any]]:
        """A list inside an item, with the pages that did not fit in the item's own query."""
        page = node[name]
        if not page["pageInfo"]["hasNextPage"]:
            return page["nodes"]
        return page["nodes"] + self._rest(node["id"], name, page["pageInfo"]["endCursor"], query, root)

    def _rest(self, id: str, name: str, after: str | None, query: str = "IssueComments",
              root: str = "issue") -> list[dict[str, Any]]:
        query, root, fields = _MORE.get(name, (query, root, COMMENT))
        archived = ",includeArchived:true" if name == "comments" else ""
        text = (f"query {query}($id:String!,$after:String)"
                f"{{{root}(id:$id){{{name}(first:250,after:$after{archived})"
                f"{{nodes{{{fields}}} {PAGE}}}}}}}")
        nodes: list[dict[str, Any]] = []
        while True:
            page = self._query(text, {"id": id, "after": after})[root][name]
            nodes += page["nodes"]
            if not page["pageInfo"]["hasNextPage"]:
                return nodes
            after = page["pageInfo"]["endCursor"]


def _since(job: dict[str, Any]) -> str | None:
    """Where the job's time window starts, if it is for one."""
    return ((job["filter"] or {}).get("updatedAt") or {}).get("gte")


def _merged(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Without the jobs that others cover. For each stream, the longest time window covers the rest."""
    out: list[dict[str, Any]] = []
    for job in jobs:
        window = _since(job)
        same = next((j for j in out if j["stream"] == job["stream"] and _since(j) and window), None)
        if same:
            same["filter"] = {"updatedAt": {"gte": min(_since(same), window, key=_time)}}
        elif job not in out:
            out.append(job)
    return out


def _comment_parent(node: dict[str, Any]) -> tuple[str, dict[str, Any], str] | None:
    """The item a comment is on, its record, and its name. None for places that are not indexed."""
    text = node["documentContent"] or {}        # inline comments hang on the text of what they are about
    if issue := node["issue"] or text.get("issue"):
        return _issue(issue["id"]), issue, issue.get("identifier", "")
    if update := node["projectUpdate"]:
        return _update(update["id"]), update, f"update on {update.get('project', {}).get('name', '')}"
    if project := node["project"] or text.get("project"):
        return _project_item(project["id"]), project, project.get("name", "")
    if doc := text.get("document"):
        return _document(doc["id"]), doc, doc.get("title") or "Untitled document"
    return None


def _changes(item_id: str, entry: dict[str, Any]) -> list[Change]:
    at, actor = _time(entry["createdAt"]), entry["actorId"] and _user(entry["actorId"])
    out = []
    if entry["fromStateId"] or entry["toStateId"]:
        old, new = ((entry[side] or {}).get("name") or ("unknown status" if entry[side + "Id"] else None)
                    for side in ("fromState", "toState"))
        out.append(Change(item_id, "status", old, new, at, actor))
    if entry["fromAssigneeId"] or entry["toAssigneeId"]:
        old, new = (entry[side] and _user(entry[side]) for side in ("fromAssigneeId", "toAssigneeId"))
        out.append(Change(item_id, "assignee", old, new, at, actor))
    return out


def _person(u: dict[str, Any]) -> Principal:
    human = not u["app"]
    return Principal(_user(u["id"]), "linear", "user", u["name"] or u["displayName"],
                     u["email"] if human else None, human and bool(u["email"]),
                     is_member=human and not u["guest"], active=u["active"])


def _link(batch: SyncBatch, src: str, rel: str, dst: str) -> None:
    batch.links.append(Link(src, rel, dst, "recorded", (src,)))


def _codes(errors: list[dict[str, Any]]) -> set[str]:
    return {str((e.get("extensions") or {}).get("code", "UNKNOWN")) for e in errors}


def _limited(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 400:
        return False
    try:
        return "RATELIMITED" in _codes(response.json().get("errors") or [])
    except ValueError:
        return False


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _user(id: str) -> str:
    return f"linear:user:{id}"


def _group(team_id: str) -> str:
    return f"linear:team:{team_id}:members"


def _team(id: str) -> str:
    return f"linear:team:{id}"


def _project(id: str) -> str:
    return f"linear:project:{id}"


def _own(issue_id: str) -> str:
    return f"linear:shared_issue:{issue_id}"


def _issue(id: str) -> str:
    return f"linear:issue:{id}"


def _project_item(id: str) -> str:
    return f"linear:project_item:{id}"


def _update(id: str) -> str:
    return f"linear:project_update:{id}"


def _document(id: str) -> str:
    return f"linear:document:{id}"


def _comment(id: str) -> str:
    return f"linear:comment:{id}"
