"""GitHub: repositories as containers, with issues, pull requests, reviews, comments and written documents.

Who may read a repository here
- Private and internal: exactly the people in the collaborators endpoint, which already includes teams, child
  teams, organisation defaults and owners. An internal repository may be readable by more people at GitHub
  than the endpoint lists. They get nothing here, because we cannot confirm it.
- Public: the current members of the organisations we index, plus the listed collaborators. Membership is a
  group whose list is replaced on every check, so people who leave lose it. Anyone on the internet can open
  a public repository, so this never shows more than GitHub does. If the collaborator list cannot be read,
  even a public repository is hidden, so that there is one rule for every repository.

Credentials: an app installation token (pass a function that returns a current one, since they last an hour)
or a fine-grained personal token. Needs read access to Metadata, Contents, Issues and Pull requests, and to
organisation Members. The collaborators endpoint also requires that the token's own user has write access;
without it the repository stays hidden.

People are matched by email only when GitHub reports an address on a domain the organisation has verified.
The public profile address is ignored. Everyone else needs an administrator's link.

What a few facts mean
- "closes" is GitHub's link between a pull request and an issue it closes or would close when merged. It is
  left out once the pull request was closed without merging.
- "code_owned_by" covers the owners named in the CODEOWNERS file, except in rules a later one replaces
  outright. Which path each owns is in properties["rules"], where the last match wins.
- A document has no author. GitHub cheaply gives only its last commit: see properties["last_changed_by"].

Issues that leave
A deleted or transferred issue just vanishes from its repository's lists. GitHub documents a "transferred"
event, but on the issue in its new repository, not in the feed of the old one. So each sync asks for the
number of issues and pull requests, 100 repositories to a query, and lists a repository's issues again when
it has fewer than we know of. Deleted single comments and reviews wait for the sweep.

What a sync costs
Lists are asked for with the ETag of the last answer, and GitHub does not count a "not modified" reply. The
tree of files is skipped while pushed_at and the default branch stay the same. Reader lists come from the
last access check, and are read again before anything new is stored if they are older than ACL_AGE.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from bisect import bisect_right
from collections.abc import Callable, Collection, Generator, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from ..models import Acl, Container, Item, Link, Principal, Scan, SyncBatch
from .http import Api, Etags, HttpError, Outlasted, RateLimited, code, default_limited, unfinished
from .markdown import visible_markdown, visible_title

log = logging.getLogger(__name__)

OVERLAP = timedelta(minutes=10)     # reread this much, in case GitHub's lists lag behind its writes
ACL_AGE = timedelta(minutes=5)      # during a long backfill, read the readers again after this
PAGE = 100
DOCS_PER_QUERY = 10
MAX_DOC_BYTES = 1_000_000
NOT_OURS = ("NOT_FOUND", "FORBIDDEN")     # GraphQL errors for a linked record this token cannot open
GONE = {404, 451}
UNAVAILABLE = {403, 404, 409, 410, 451}
EXPECTED = {409, 410}   # 409: empty repository, 410: issues switched off. Nothing is wrong.
READERS_LAST = timedelta(hours=1)           # how old an access check may be for a sync to build on it
SLOW_CHECK = timedelta(minutes=40)          # the store hides private content an hour after its check
RETRIES_PER_SYNC = 50
LIMITED_LISTS = 3       # this many refused reader lists in a row end a round: GitHub is refusing too much

DOC_FOLDERS = {"doc", "docs", "documentation"}
VENDORED = {"node_modules", "vendor", "third_party"}      # nothing in them is a document
# Where only READMEs and documentation folders are read: more of other people's code, and build output
GENERATED = {"bower_components", "third-party", "site-packages", ".venv", "venv", "dist", "build", "target"}
DOC_SUFFIXES = {"md", "mdx", "markdown", "rst", "txt", "adoc"}
# Text files that configure a build, unless they are in a documentation folder
BUILD_FILES = re.compile(r"(requirements|constraints)([-_.].*)?\.txt|cmakelists\.txt")
DOC_RULES = 2       # raise when is_document() takes more files, so that unchanged trees are read again
EMPTY = "empty"         # stands for the tree of a repository without commits, or without files
NO_FILES = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"    # git's tree with nothing in it
CODEOWNERS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")    # GitHub uses the first that exists

NODES = """query Details($ids: [ID!]!) { nodes(ids: $ids) { __typename
  ... on PullRequest { id
    closingIssuesReferences(first: 100) { nodes { number repository { databaseId } } }
    reviews(first: 100) { nodes { ...R } pageInfo { hasNextPage endCursor } } }
  ... on Issue { id
    duplicateOf { number repository { databaseId } }
    parent { number repository { databaseId } }
    blockedBy(first: 100) { nodes { number repository { databaseId } } } } } }
fragment R on PullRequestReview { body state submittedAt updatedAt url
  author { login ... on User { databaseId } } }"""

REVIEWS = """query Reviews($id: ID!, $after: String) { node(id: $id) { ... on PullRequest {
  reviews(first: 100, after: $after) { nodes { ...R } pageInfo { hasNextPage endCursor } } } } }
fragment R on PullRequestReview { body state submittedAt updatedAt url
  author { login ... on User { databaseId } } }"""

REVIEW_IDS = """query ReviewIds($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) { pullRequests(first: 50, after: $after) {
    nodes { id number reviews(first: 100) { nodes { body state url } pageInfo { hasNextPage endCursor } } }
    pageInfo { hasNextPage endCursor } } } }"""

COUNTS = """query Counts($ids: [ID!]!) { nodes(ids: $ids) { ... on Repository { databaseId
  issues { totalCount } pullRequests { totalCount } } } }"""

ALIVE = "query Alive { rateLimit { remaining } }"

EMAILS = """query Emails($ids: [ID!]!, $org: String!) { nodes(ids: $ids) {
  ... on User { databaseId organizationVerifiedDomainEmails(login: $org) } } }"""


class Gone(Exception):
    """The repository no longer exists for this credential."""


class GraphQLError(HttpError):
    pass


def _time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _user(uid: Any) -> str:
    return f"github:user:{uid}"


def _issue(repo_id: Any, number: Any) -> str:
    """Issues and pull requests share one number series, and "#12" does not say which it means."""
    return f"github:issue:{repo_id}/{number}"


def _review_id(url: str) -> str:
    # GraphQL gives review ids as 32-bit integers, which current ids no longer fit. The URL has the full one.
    return "github:review:" + url.rsplit("pullrequestreview-", 1)[-1]


def _identity(repo: dict) -> tuple:
    """What decides which repository a name means and who may read it."""
    return repo["id"], repo["full_name"], repo.get("private"), repo.get("visibility")


def _shown(review: dict) -> bool:
    """Only the reviewer can see a pending review."""
    return review["state"] != "PENDING"


def is_document(path: str) -> bool:
    *folders, name = path.lower().split("/")
    if VENDORED & set(folders):
        return False
    stem, _, suffix = name.rpartition(".")
    if stem == "readme" or name == "readme":
        return suffix in DOC_SUFFIXES or name == "readme"
    if suffix not in DOC_SUFFIXES:
        return False
    return bool(DOC_FOLDERS & set(folders)) or not (GENERATED & set(folders) or BUILD_FILES.fullmatch(name))


def is_markdown(path: str) -> bool:
    """GitHub shows other text files, a README without a suffix among them, with everything in them."""
    return path.lower().rpartition(".")[2] in ("md", "mdx", "markdown")


def parse_codeowners(text: str) -> list[dict[str, Any]]:
    """The rules in file order. In GitHub the last matching rule wins."""
    rules = []
    for line in text.splitlines():
        # "\ " is a space inside the pattern; "#" starts a comment.
        parts = re.split(r"(?<!\\)\s+", re.sub(r"(^|\s)#.*", "", line).strip())
        if parts[0]:
            rules.append({"path": parts[0].replace("\\ ", " "), "owners": parts[1:]})
    return rules


def effective_rules(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Without the rules that a later catch-all or a later rule for the same path replaces."""
    return [rule for i, rule in enumerate(rules)
            if not any(later["path"] in ("*", "**", rule["path"]) for later in rules[i + 1:])]


def add_number(ranges: list[list[int]], n: int) -> bool:
    """Add n to sorted ranges such as [[1, 250], [252, 300]]. False if it was there."""
    i = bisect_right(ranges, [n, float("inf")])
    if i and ranges[i - 1][1] >= n:
        return False
    before, after = i > 0 and ranges[i - 1][1] == n - 1, i < len(ranges) and ranges[i][0] == n + 1
    if before and after:
        ranges[i - 1][1] = ranges.pop(i)[1]
    elif before:
        ranges[i - 1][1] = n
    elif after:
        ranges[i][0] = n
    else:
        ranges.insert(i, [n, n])
    return True


class Closed(HttpError):
    """The repository's own list refused us. Only this, and never a failed detail, empties what we have."""


@dataclass
class _Checked:
    """What the last complete access check found, and the store has been given. Syncs build on it."""
    at: datetime
    # The repository as its reader list was read, and when, by id.
    readers: dict[str, tuple[dict, datetime]] = field(default_factory=dict)
    people: dict[int, Principal] = field(default_factory=dict)
    logins: dict[str, str] = field(default_factory=dict)


@dataclass
class _Shared:
    checked: _Checked | None = None
    start: str | None = None    # the repository a round starts with: the first one an earlier round left out


class GitHubConnector:
    source = "github"

    def __init__(self, token: str | Callable[[], str], client: httpx.Client | None = None, *,
                 include: Collection[str] = (), base_url: str = "https://api.github.com",
                 now: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        """include: owners ("acme") or repositories ("acme/api"). If empty, everything the token sees."""
        self._token = token if callable(token) else lambda: token
        self._include = {x.lower() for x in include}
        self._now = now
        client = client or httpx.Client(timeout=30)
        # Enterprise Server has REST under /api/v3 and GraphQL beside it, at /api/graphql.
        rest = base_url.rstrip("/")
        self._graphql_url = rest.removesuffix("v3") + "graphql" if rest.endswith("/api/v3") else "graphql"

        self._shared, etags = _Shared(), Etags()

        def api(reserve: float) -> Api:
            return Api(base_url, self._auth, client=client, now=now, sleep=sleep, reserve=reserve,
                       limited=_limited, etags=etags)

        # A sweep reads as much as a backfill, so it must not hold up the light check either.
        self._content_api, self._sweep_api, self._access_api = api(0.1), api(0.1), api(0.0)

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "indexer"}

    def _run(self, api: Api) -> _Run:
        return _Run(api, self._now, self._include, self._token().startswith("ghs_"), self._shared,
                    self._graphql_url)

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        return self._run(self._content_api).sync(cursor, incarnation)

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        return self._run(self._sweep_api if sweep else self._access_api).access(sweep)


class _Run:
    """One call of sync() or access(). It holds all changing state, so calls may run side by side."""
    source = GitHubConnector.source

    def __init__(self, api: Api, now: Callable[[], float], include: set[str], installation: bool,
                 shared: _Shared, graphql_url: str) -> None:
        self._api, self._now, self._include, self._installation = api, now, include, installation
        self._shared, self._graphql_url = shared, graphql_url
        self._failed: list[tuple[str, HttpError]] = []      # what could not be read, for the end of the run
        self._limited = 0                   # reader lists refused by a rate limit, in a row
        self._left_out: list[tuple[str, HttpError]] = []    # repositories a round did not get to
        self._counts: dict[str, tuple[int, datetime]] = {}  # issues and pull requests, and when we asked
        self._org_groups: dict[str, str] = {}       # organisation login to the group of its members
        self._people: dict[int, Principal] = {}     # already sent
        self._logins: dict[str, str] = {}

    # Failures

    def _fail(self, what: str, error: HttpError) -> None:
        """Note it and carry on, unless every other request would fail as well."""
        if error.status == 401 or isinstance(error, RateLimited) and not isinstance(error, Outlasted):
            raise error
        if error.status is None or error.status >= 500:
            self._alive(error)
        log.warning("GitHub: could not read %s%s", what, code(error))
        self._failed.append((what, error))

    def _alive(self, error: HttpError) -> None:
        """Raise the error if GitHub as a whole is down, rather than fail at everything one by one."""
        try:
            if isinstance(error, GraphQLError) or "graphql" in str(error):
                self._graphql(ALIVE, {})
            else:
                self._api.get("rate_limit")     # not counted
        except HttpError:
            raise error from None

    def _finish(self) -> None:
        if self._failed:
            raise unfinished(self._failed)

    # Requests

    def _clock(self) -> datetime:
        return datetime.fromtimestamp(self._now(), UTC)

    def _graphql(self, query: str, variables: dict[str, Any], tolerate: Collection[str] = ()) -> dict:
        reply = self._api.post(self._graphql_url, {"query": query, "variables": variables}).json()
        kinds = {e.get("type", "unknown") for e in reply.get("errors") or ()}
        if kinds - set(tolerate) or reply.get("data") is None:
            raise GraphQLError(f"GraphQL failed: {', '.join(sorted(kinds)) or 'no data'}")
        return reply["data"]

    def _list(self, path: str, params: dict | None = None, key: str | None = None) -> list[dict]:
        rows: list[dict] = []
        for page in self._api.pages(path, {"per_page": PAGE, **(params or {})}, cached=True):
            rows += page.json()[key] if key else page.json()
        return rows

    def _get_list(self, path: str, params: dict | None = None, *, cached: bool = False) -> httpx.Response:
        """A request for the content list itself, whose refusal is an answer about that list."""
        try:
            return self._api.get(path, params, cached=cached)
        except HttpError as e:
            if e.status in UNAVAILABLE and not isinstance(e, RateLimited):
                raise Closed(str(e), e.status) from e
            raise

    def _updated_since(self, path: str, since: datetime | None, **params: str) -> Iterator[list[dict]]:
        """Pages in order of update. Each page starts from the last time seen, not from a page number, because
        an item updated while we read moves to the end and would push its neighbours past a page border."""
        def read(number: int, cached: bool = False) -> httpx.Response:
            return self._get_list(path, {"sort": "updated", "direction": "asc", "per_page": PAGE,
                                         "page": number, "since": _stamp(since), **params}, cached=cached)

        page, restarts, before, first = 1, 0, [], True
        while True:
            response = read(page, cached=first)     # if nothing changed, there is only this one
            first = False
            rows = response.json()
            if page > 1 and [x["id"] for x in read(page - 1).json()] != [x["id"] for x in before]:
                # Something moved, so a row may have slipped past the border between these pages.
                restarts += 1
                if restarts > 5:
                    raise HttpError("a GitHub list kept changing while it was read")
                page = 1
                continue
            yield rows
            if "next" not in response.links:
                return
            # One second back, since many items can share a second. If that is no progress, turn the page.
            next_since = _time(rows[-1]["updated_at"]) - timedelta(seconds=1) if rows else since
            if rows and (since is None or next_since > since):
                since, page = next_since, 1
            else:
                page, before = page + 1, rows

    # Containers and readers

    def _repositories(self) -> list[dict]:
        def read() -> list[dict]:
            if self._installation:
                return self._list("installation/repositories", key="repositories")
            return self._list("user/repos")

        repos = read()
        if len(repos) > PAGE:
            # A repository that disappears between two pages hides another. Reading twice finds that one.
            repos = list(({r["id"]: r for r in repos} | {r["id"]: r for r in read()}).values())
        if self._include:
            repos = [r for r in repos
                     if {r["full_name"].lower(), r["owner"]["login"].lower()} & self._include]
        self._org_groups |= {r["owner"]["login"]: f"github:org:{r['owner']['id']}:members"
                             for r in repos if r["owner"]["type"] == "Organization"}
        return repos

    def _people_batches(self, collaborators: list[dict]) -> Iterator[SyncBatch]:
        """Members first, since a slow email lookup must not delay the removal of somebody who left."""
        found: dict[str, list[dict]] = {}
        for org, group in sorted(self._org_groups.items()):
            batch = SyncBatch(self.source, self._clock())
            batch.principals = [Principal(group, self.source, "group", org, is_member=False)]
            try:
                found[org] = self._list(f"orgs/{org}/members")
                batch.members = {group: [_user(u["id"]) for u in found[org]]}
            except HttpError as e:
                self._fail(f"members of {group}", e)
                batch.members = {group: None}
            yield batch
        batch = SyncBatch(self.source, self._clock())
        emails: dict[int, str] = {}
        for org, users in found.items():
            emails |= self._emails(org, users)
        batch.principals = self._principals([u for users in found.values() for u in users] + collaborators,
                                            emails)
        yield batch

    def _emails(self, org: str, users: list[dict]) -> dict[int, str]:
        emails: dict[int, str] = {}
        try:
            for i in range(0, len(users), PAGE):
                ids = [u["node_id"] for u in users[i:i + PAGE]]
                found = self._graphql(EMAILS, {"ids": ids, "org": org}, tolerate=NOT_OURS)
                for node in found["nodes"]:
                    if node and node.get("organizationVerifiedDomainEmails"):
                        emails[node["databaseId"]] = node["organizationVerifiedDomainEmails"][0]
        except HttpError as e:
            self._fail(f"verified emails of {self._org_groups[org]}", e)
        return emails

    def _principals(self, users: Iterable[dict | None],
                    emails: dict[int, str] | None = None) -> list[Principal]:
        """The users not sent yet in this run. is_member stays False: that flag cannot be taken back from
        somebody GitHub no longer lists, so membership is a group instead."""
        new = []
        for u in users:
            if not u or u.get("id") is None or u["id"] in self._people:
                continue
            email = (emails or {}).get(u["id"])
            p = Principal(_user(u["id"]), self.source, "user", u["login"], email, email is not None,
                          is_member=False)
            self._people[u["id"]] = p
            self._logins[u["login"].lower()] = p.id
            new.append(p)
        return new

    def _container(self, repo: dict, read_at: datetime) -> tuple[Container, list[dict]]:
        """read_at is when `repo` was read. The list carries that time and no later one, because it depends
        on whether the repository was public then, and another check may have seen it change since."""
        try:
            users = self._list(f"repos/{repo['full_name']}/collaborators", {"affiliation": "all"})
            complete, self._limited = True, 0
        except HttpError as e:
            self._limited = self._limited + 1 if isinstance(e, Outlasted) else 0
            self._fail(f"readers of github:repo:{repo['id']}", e)
            users, complete = [], False
        readers = {_user(u["id"]) for u in users if (u.get("permissions") or {}).get("pull") is True}
        public = repo.get("private") is False and repo.get("visibility", "public") == "public"
        if public:
            readers |= set(self._org_groups.values())
        acl = Acl("members" if public else "restricted", frozenset(readers), read_at, complete)
        return (Container(f"github:repo:{repo['id']}", self.source, "repository", repo["full_name"], acl,
                          repo["html_url"]), users)

    def _access(self, repos: dict[str, _Guard], state: dict | None = None) -> Iterator[SyncBatch]:
        """Batches that settle who can read what. Fills `repos` with a guard for each repository."""
        checked = _Checked(self._clock())
        read_at = checked.at
        listed = {str(r["id"]): r for r in self._repositories()}
        yield self._all_containers(listed, read_at, state)
        users: list[dict] = []

        def settle(rid: str, repo: dict) -> SyncBatch:
            container, readers = self._container(repo, read_at)
            repos[rid] = _Guard(self, repo, read_at)
            checked.readers[rid] = repo, read_at
            users.extend(readers)
            return SyncBatch(self.source, read_at, containers=[container])

        warned = False
        order = list(listed)
        if self._shared.start in listed:
            first = order.index(self._shared.start)
            order = order[first:] + order[:first]
        self._limited = 0
        for n, rid in enumerate(order, 1):
            yield settle(rid, listed[rid])
            if self._limited >= LIMITED_LISTS and n < len(order):
                # The others keep the readers they have, and are not recorded as checked. They go first next
                # time, so that lists which stay refused can not keep the same ones out for good.
                self._shared.start = order[n]
                self._left_out = [(f"{len(order) - n} repositories not checked",
                                   RateLimited("GitHub keeps limiting requests", self._now()))]
                self._failed += self._left_out
                break
            if not warned and self._clock() - checked.at > SLOW_CHECK:
                warned = True
                log.warning("GitHub: only %d of %d repositories were checked in %s. The store hides private "
                            "content whose readers were last checked an hour ago", n, len(listed), SLOW_CHECK)
        # Readers are asked for by name. If a name changed hands meanwhile, they belong to another repository.
        read_at = self._clock()
        again = {str(r["id"]): r for r in self._repositories()}
        for rid in listed.keys() - again.keys():
            repos.pop(rid, None)
            checked.readers.pop(rid, None)
            yield SyncBatch(self.source, read_at, deleted_containers=[f"github:repo:{rid}"])
        for rid, repo in again.items():
            if rid not in listed or _identity(repo) != _identity(listed[rid]):
                yield settle(rid, repo)
        yield from self._people_batches(users)
        if warned:
            self._failed.append((f"all reader lists in time: they took {self._clock() - checked.at}, and "
                                 "private content is hidden after an hour", HttpError("slow")))
        # The caller asked for more, so the store has all of it by now. A sync that built on readers the store
        # lacks could put new private text under an old public list.
        checked.people, checked.logins = dict(self._people), dict(self._logins)
        if not self._shared.checked or self._shared.checked.at <= checked.at:
            self._shared.checked = checked

    def _all_containers(self, listed: dict[str, dict], read_at: datetime, state: dict | None) -> SyncBatch:
        if state is not None:
            state["repos"] = {k: v for k, v in state["repos"].items() if k in listed}
        return SyncBatch(self.source, read_at, _dump(state),
                         all_containers=frozenset(f"github:repo:{i}" for i in listed))

    def _reuse(self, repos: dict[str, _Guard], state: dict, incarnation: Callable[[str], int | None]
               ) -> SyncBatch | None:
        """Build on the last access check, if it still describes the repositories we see now."""
        checked, read_at = self._shared.checked, self._clock()
        if not checked or read_at - checked.at > READERS_LAST:
            return None
        listed = {str(r["id"]): r for r in self._repositories()}
        for rid, repo in listed.items():
            known = checked.readers.get(rid)
            if (not known or _identity(known[0]) != _identity(repo)
                    or incarnation(f"github:repo:{rid}") is None):
                repos.clear()
                return None
            repos[rid] = _Guard(self, repo, known[1])
        self._people, self._logins = dict(checked.people), dict(checked.logins)
        return self._all_containers(listed, read_at, state)

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        """The sweep covers issues and comments. sync() lists documents in full whenever they change."""
        repos: dict[str, _Guard] = {}
        yield from self._access(repos)
        for guard in repos.values() if sweep else ():
            for prefix, what, ids_of in (("issue", "issues", self._issue_ids),
                                         ("comment", "comments", self._comment_ids),
                                         ("review_comment", "review comments", self._review_comment_ids),
                                         ("review", "reviews", self._review_ids)):
                observed = self._clock()
                try:
                    ids = frozenset(ids_of(guard.repo))
                    if update := guard.confirm():
                        yield update
                except Gone:
                    break
                except HttpError as e:
                    if not (isinstance(e, Closed) and e.status in EXPECTED):
                        self._fail(f"{what} of github:repo:{guard.repo['id']}", e)
                    continue
                yield SyncBatch(self.source, observed, scans=[_scan(guard.repo["id"], prefix, ids)])
        self._finish()

    def _issue_ids(self, repo: dict) -> set[str]:
        pages = self._updated_since(f"repos/{repo['full_name']}/issues", None, state="all")
        return {_issue(repo["id"], x["number"]) for rows in pages for x in rows}

    def _comment_ids(self, repo: dict) -> set[str]:
        pages = self._updated_since(f"repos/{repo['full_name']}/issues/comments", None)
        return {f"github:comment:{x['id']}" for rows in pages for x in rows}

    def _review_comment_ids(self, repo: dict) -> set[str]:
        pages = self._updated_since(f"repos/{repo['full_name']}/pulls/comments", None)
        return {f"github:review_comment:{x['id']}" for rows in pages for x in rows}

    def _review_ids(self, repo: dict) -> set[str]:
        owner, name = repo["full_name"].split("/")
        ids: set[str] = set()
        after = None
        while True:
            data = self._graphql(REVIEW_IDS, {"owner": owner, "name": name, "after": after})
            pulls = data["repository"]["pullRequests"]
            for pull in pulls["nodes"]:
                ids |= {_review_id(x["url"]) for x in self._all_reviews(pull) if _shown(x) and x["body"]}
            if not pulls["pageInfo"]["hasNextPage"]:
                return ids
            after = pulls["pageInfo"]["endCursor"]

    # Content

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        """The cursor holds, per repository, the last update time seen in each list, the last file tree, and
        the incarnation of the stored container these belong to."""
        state = json.loads(cursor) if cursor else {"v": 1, "repos": {}}
        repos: dict[str, _Guard] = {}
        if reused := self._reuse(repos, state, incarnation):
            yield reused
        else:
            yield from self._access(repos, state)
            self._failed[:] = self._left_out    # access() reports lists; unread content is ours
        self._count(repos)
        for rid, guard in repos.items():
            progress = state["repos"].setdefault(rid, {})
            # Titles, keys and URLs contain the name, so a renamed repository is read again too.
            basis = {"name": guard.repo["full_name"], "incarnation": incarnation(f"github:repo:{rid}")}
            if progress.get("basis") != basis:
                progress.clear()
                progress["basis"] = basis
            try:
                for batch in self._content(guard, progress):
                    if not batch.containers:    # these come before the content that `progress` already has
                        batch.cursor = _dump(state)
                    yield batch
            except Gone:
                state["repos"].pop(rid, None)
                yield SyncBatch(self.source, self._clock(), _dump(state),
                                deleted_containers=[f"github:repo:{rid}"])
            except HttpError as e:
                self._fail(f"github:repo:{rid}", e)
        yield SyncBatch(self.source, self._clock(), _dump(state))
        self._finish()

    def _count(self, repos: dict[str, _Guard]) -> None:
        ids = [g.repo["node_id"] for g in repos.values()]
        for i in range(0, len(ids), PAGE):
            asked = self._clock()
            try:
                nodes = self._graphql(COUNTS, {"ids": ids[i:i + PAGE]}, tolerate=NOT_OURS)["nodes"]
            except HttpError as e:
                self._fail("the number of issues in each repository", e)
                continue
            for n in nodes:
                if n:
                    total = n["issues"]["totalCount"] + n["pullRequests"]["totalCount"]
                    self._counts[str(n["databaseId"])] = total, asked

    def _content(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        """Each list on its own, so that one we cannot read does not hold up the others."""
        for prefix, what, stream in (("retry", "records that failed before", self._again),
                                     ("issue", "issues", self._issues),
                                     ("comment", "comments", self._comments),
                                     ("review_comment", "review comments", self._review_comments),
                                     ("doc", "documents", self._documents)):
            observed = self._clock()
            try:
                yield from stream(guard, progress)
            except HttpError as e:      # the cursor has not passed the page that failed
                if not isinstance(e, Closed):
                    self._fail(f"{what} of github:repo:{guard.repo['id']}", e)
                    continue
                if update := guard.confirm():
                    yield update
                if e.status not in EXPECTED:
                    self._fail(f"{what} of github:repo:{guard.repo['id']}", e)
                # The repository is there but this list is closed to us. We can not learn any more what is
                # deleted from it, so drop what we have, and read it all if it reopens.
                for name in {"issue": ("issues", "numbers", "gap"), "comment": ("comments",),
                             "review_comment": ("review_comments",),
                             "doc": ("tree", "docs", "pushed", "bad_docs")}[prefix]:
                    progress.pop(name, None)
                    progress.pop(f"{name}_seen", None)
                scans = [_scan(guard.repo["id"], prefix)]
                if prefix == "issue":       # reviews are read with their pull request
                    scans.append(_scan(guard.repo["id"], "review"))
                yield SyncBatch(self.source, observed, scans=scans)

    def _changed(self, guard: _Guard, progress: dict, name: str, path: str,
                 add: Callable[[_Guard, dict, SyncBatch, list[dict]], None], **params: str
                 ) -> Iterator[SyncBatch]:
        since = _time(progress[name]) - OVERLAP if name in progress else None
        pages = self._updated_since(f"repos/{guard.repo['full_name']}/{path}", since, **params)
        first = True
        while True:
            batch = SyncBatch(self.source, self._clock())
            rows = next(pages, None)
            if rows is None:
                return
            # The overlap brings back the newest rows every time. They need no work if nothing in them moved.
            seen = _digest(rows)
            if rows and not (first and seen == progress.get(f"{name}_seen")):
                add(guard, progress, batch, rows)
                if update := guard.confirm():
                    yield update
                progress[name] = max(progress.get(name, ""), rows[-1]["updated_at"])
                progress[f"{name}_seen"] = seen
                yield batch
            first = False

    # A record that fails is stored as far as it can be, and stays in progress["retry"] by its path with the
    # number of tries. Every sync tries again and reports it, until it works or is deleted.

    def _again(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        waiting = progress.get("retry") or {}
        batch = SyncBatch(self.source, self._clock())
        rows: dict[str, list[dict]] = {"issues": [], "issues/comments": [], "pulls/comments": []}
        for path in sorted(waiting, key=waiting.get)[:RETRIES_PER_SYNC]:
            kind, number = path.rsplit("/", 1)
            try:
                row = self._api.get(f"repos/{guard.repo['full_name']}/{path}").json()
            except HttpError as e:
                if e.status not in GONE | {410}:
                    waiting[path] += 1
                    self._fail(f"{path} of github:repo:{guard.repo['id']}", e)
                    continue
                row = None
            if row and row["html_url"].startswith(guard.repo["html_url"] + "/"):
                rows[kind].append(row)
            else:       # deleted, or moved to another repository
                del waiting[path]
                batch.deleted_items.append({
                    "issues": _issue(guard.repo["id"], number), "issues/comments": f"github:comment:{number}",
                    "pulls/comments": f"github:review_comment:{number}"}[kind])
        for kind, add in (("issues", self._put_issues), ("issues/comments", self._put_comments),
                          ("pulls/comments", self._put_review_comments)):
            if rows[kind]:
                add(guard, progress, batch, rows[kind])
        if batch.items or batch.deleted_items:
            if update := guard.confirm():
                yield update
            yield batch

    def _build(self, guard: _Guard, progress: dict, batch: SyncBatch, path: str,
               *ways: Callable[[SyncBatch], None], broken: bool = False) -> None:
        """Add a record to the batch in the first of these ways that works. Only the first is complete."""
        error: Exception | None = GraphQLError("no details", 200) if broken else None
        retry = progress.setdefault("retry", {})
        for way in ways:
            part = SyncBatch(self.source, batch.observed_at)
            try:
                way(part)
            except RateLimited:
                raise
            except (HttpError, KeyError, TypeError, ValueError, AttributeError) as e:
                error = error or e
                continue
            for name in ("principals", "items", "links", "changes"):
                getattr(batch, name).extend(getattr(part, name))
            break
        if error:
            retry[path] = retry.get(path, 0) + 1
            self._fail(f"{path} of github:repo:{guard.repo['id']}", error if isinstance(error, HttpError)
                       else HttpError(f"{type(error).__name__} in {path}", 200))
        else:
            retry.pop(path, None)

    # Issues

    def _put_issues(self, guard: _Guard, progress: dict, batch: SyncBatch, rows: list[dict]) -> None:
        def read(ids: list[str]) -> dict:
            data = self._graphql(NODES, {"ids": ids}, tolerate=NOT_OURS)
            return {n["id"]: n for n in data["nodes"] if n and "id" in n}

        details: dict[str, dict] = {}
        for i in range(0, len(rows), 50):
            details |= self._api.split([x["node_id"] for x in rows[i:i + 50]], read, self._alive)[0]
        for row in rows:
            more = details.get(row["node_id"])
            self._build(guard, progress, batch, f"issues/{row['number']}",
                        lambda part, row=row, more=more: self._add_issue(part, guard.repo, row, more or {}),
                        lambda part, row=row: self._add_issue(part, guard.repo, row, {}),
                        broken=more is None)

    def _issues(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        numbers, new = progress.setdefault("numbers", []), []

        def add(guard: _Guard, progress: dict, batch: SyncBatch, rows: list[dict]) -> None:
            self._put_issues(guard, progress, batch, rows)
            new.extend(row for row in rows if add_number(numbers, row["number"]))

        yield from self._changed(guard, progress, "issues", "issues", add, state="all")
        yield from self._departed(guard, progress, new)

    def _departed(self, guard: _Guard, progress: dict, new: list[dict]) -> Iterator[SyncBatch]:
        """Remove the issues that were deleted or transferred, with everything said in them."""
        if not (counted := self._counts.get(str(guard.repo["id"]))):
            return
        total, asked = counted

        def gap(known: int, rows: list[dict]) -> int:
            """How many more GitHub counts than we know. Its count lacks what was opened after we asked."""
            return total - known + sum(_time(row["created_at"]) > asked for row in rows)

        known = sum(b - a + 1 for a, b in progress["numbers"])
        now, usual = gap(known, new), progress.get("gap", 0)    # usual: GitHub may count what it won't list
        if now >= usual:
            progress["gap"] = now
            return
        observed = self._clock()
        pages = self._updated_since(f"repos/{guard.repo['full_name']}/issues", None, state="all")
        rows = [x for page in pages for x in page]
        if update := guard.confirm():
            yield update
        there = {x["number"]: x for x in rows}
        gone = [n for a, b in progress["numbers"] for n in range(a, b + 1) if n not in there]
        for i in range(0, len(gone), 500):
            yield SyncBatch(self.source, observed, scans=[
                Scan(f"github:repo:{guard.repo['id']}", frozenset(), thread_id=_issue(guard.repo["id"], n))
                for n in gone[i:i + 500]])
        for n in gone:
            progress.get("retry", {}).pop(f"issues/{n}", None)
        # Only after the scans were stored, so that a crash repeats them.
        progress["numbers"][:] = []
        for n in sorted(there):
            add_number(progress["numbers"], n)
        progress["gap"] = gap(len(there), list(there.values()))

    def _add_issue(self, batch: SyncBatch, repo: dict, row: dict, more: dict) -> None:
        rid, iid = repo["id"], _issue(repo["id"], row["number"])
        key = f"{repo['full_name']}#{row['number']}"
        pull = row.get("pull_request")
        assignees = [u for u in row.get("assignees") or [row.get("assignee")] if u]
        batch.principals += self._principals([row["user"], *assignees])
        reviews = [r for r in self._all_reviews(more) if _shown(r)]
        title, title_cut = visible_title(row["title"])
        body, cut = visible_markdown(row.get("body") or "")
        properties = _present(
            key=key, truncated=cut or title_cut or None,
            assignee=_user(assignees[0]["id"]) if assignees else None,
            assignees=[_user(u["id"]) for u in assignees] if len(assignees) > 1 else None,
            labels=[x if isinstance(x, str) else x["name"] for x in row.get("labels") or ()],
            milestone=(row.get("milestone") or {}).get("title"), draft=row.get("draft"),
            state_reason=row.get("state_reason"), closed_at=row.get("closed_at"),
            merged_at=(pull or {}).get("merged_at"),
            reviews=[_present(by=_author(r), state=r["state"].lower(), at=r["submittedAt"]) for r in reviews])
        batch.items.append(Item(
            iid, self.source, f"github:repo:{rid}", "pull_request" if pull else "issue",
            title, body, _time(row["created_at"]), _time(row["updated_at"]),
            _user(row["user"]["id"]) if row["user"] else None, row["html_url"], iid,
            "merged" if pull and pull.get("merged_at") else row["state"], properties))

        def link(src: str, rel: str, dst: str) -> None:
            batch.links.append(Link(src, rel, dst, "recorded", (iid,)))

        def target(node: dict) -> str:
            return _issue(node["repository"]["databaseId"], node["number"])

        for u in assignees:
            link(iid, "assigned_to", _user(u["id"]))
        abandoned = pull and row["state"] == "closed" and not pull.get("merged_at")
        for node in (more.get("closingIssuesReferences") or {}).get("nodes") or ():
            if node and not abandoned:
                link(iid, "closes", target(node))
        for node in (more.get("blockedBy") or {}).get("nodes") or ():
            if node:
                link(target(node), "blocks", iid)
        if more.get("parent"):
            link(iid, "part_of", target(more["parent"]))
        if more.get("duplicateOf"):
            link(iid, "duplicates", target(more["duplicateOf"]))

        for r in reviews:
            author = r["author"] or {}
            batch.principals += self._principals([{"id": author.get("databaseId"),
                                                   "login": author.get("login")}])
            if r["body"]:       # an approval without text is a property of the pull request, not an item
                body, cut = visible_markdown(r["body"])
                batch.items.append(Item(
                    _review_id(r["url"]), self.source, f"github:repo:{rid}", "comment", f"Review of {key}",
                    body, _time(r["submittedAt"]), _time(r["updatedAt"]), _author(r), r["url"], iid,
                    r["state"].lower(), _present(type="review", truncated=cut or None)))

    def _all_reviews(self, pull: dict) -> list[dict]:
        page = pull.get("reviews")
        if not page:
            return []
        reviews = list(page["nodes"])
        while page["pageInfo"]["hasNextPage"]:
            page = self._graphql(REVIEWS, {"id": pull["id"], "after": page["pageInfo"]["endCursor"]}
                                 )["node"]["reviews"]
            reviews += page["nodes"]
        return reviews

    def _comments(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        return self._changed(guard, progress, "comments", "issues/comments", self._put_comments)

    def _put_comments(self, guard: _Guard, progress: dict, batch: SyncBatch, rows: list[dict]) -> None:
        for row in rows:
            self._build(guard, progress, batch, f"issues/comments/{row['id']}",
                        lambda part, row=row: self._add_comment(
                            part, guard.repo, row, f"github:comment:{row['id']}", row["issue_url"],
                            "Comment on", {"type": "comment"}))

    def _review_comments(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        return self._changed(guard, progress, "review_comments", "pulls/comments", self._put_review_comments)

    def _put_review_comments(self, guard: _Guard, progress: dict, batch: SyncBatch,
                             rows: list[dict]) -> None:
        def add(part: SyncBatch, row: dict) -> None:
            reply = row.get("in_reply_to_id")
            self._add_comment(part, guard.repo, row, f"github:review_comment:{row['id']}",
                              row["pull_request_url"], f"Comment on {row['path']} in",
                              _present(type="review_comment", path=row["path"], line=row.get("line"),
                                       in_reply_to=f"github:review_comment:{reply}" if reply else None))

        for row in rows:
            self._build(guard, progress, batch, f"pulls/comments/{row['id']}",
                        lambda part, row=row: add(part, row))

    def _add_comment(self, batch: SyncBatch, repo: dict, row: dict, cid: str, parent_url: str, prefix: str,
                     properties: dict) -> None:
        number, author = parent_url.rsplit("/", 1)[-1], row["user"]
        batch.principals += self._principals([author])
        body, cut = visible_markdown(row.get("body") or "")
        batch.items.append(Item(
            cid, self.source, f"github:repo:{repo['id']}", "comment",
            f"{prefix} {repo['full_name']}#{number}", body,
            _time(row["created_at"]), _time(row["updated_at"]), _user(author["id"]) if author else None,
            row["html_url"], _issue(repo["id"], number), None,
            properties | _present(truncated=cut or None)))

    # Files

    def _tree(self, repo: dict, ref: str) -> tuple[dict[str, str], str]:
        """The hash of every document by path, and the tree's own id."""
        def read(ref: str, folder: str) -> tuple[list[dict], str]:
            path = f"repos/{repo['full_name']}/git/trees/{ref}"
            get = self._api.get if folder else self._get_list
            tree = get(path, {"recursive": 1}, cached=True).json()
            if not tree["truncated"]:
                return [e | {"path": folder + e["path"]} for e in tree["tree"]], tree["sha"]
            tree = get(path).json()     # too large in one piece: go folder by folder
            if tree["truncated"]:
                raise HttpError("a folder is too large for GitHub to list")
            entries = []
            for e in tree["tree"]:
                if e["type"] != "tree":
                    entries.append(e | {"path": folder + e["path"]})
                elif e["path"].lower() not in VENDORED:
                    entries += read(e["sha"], f"{folder}{e['path']}/")[0]
            return entries, tree["sha"]

        entries, sha = read(ref, "")
        files = {e["path"]: e["sha"] for e in entries
                 if e["type"] == "blob" and e["mode"] != "120000" and e.get("size", 0) <= MAX_DOC_BYTES}
        owners = next((p for p in CODEOWNERS if p in files), None)
        return {p: h for p, h in files.items() if is_document(p) or p == owners}, sha

    def _no_files(self, repo: dict) -> bool:
        """GitHub answers 404 for the tree of a branch whose commits left no file. Only the branch naming
        git's empty tree proves that this is why."""
        branch = quote(repo["default_branch"])
        try:
            found = self._api.get(f"repos/{repo['full_name']}/branches/{branch}").json()
        except RateLimited:
            raise
        except HttpError:
            return False
        return found["commit"]["commit"]["tree"]["sha"] == NO_FILES

    def _old_tree(self, repo: dict, sha: str | None) -> dict[str, str] | None:
        """None if it is gone, as after a force push."""
        if sha == EMPTY:
            return {}
        try:
            return self._tree(repo, sha)[0] if sha else None
        except HttpError as e:
            if isinstance(e, RateLimited) or e.status not in UNAVAILABLE | {422}:
                raise
            return None

    def _documents(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        repo = guard.repo
        if progress.get("rules") != DOC_RULES:
            for name in ("tree", "docs", "pushed"):
                progress.pop(name, None)
            progress["rules"] = DOC_RULES
        pushed = [repo.get("pushed_at"), repo["default_branch"]]
        if pushed == progress.get("pushed") and "docs" not in progress and not progress.get("bad_docs"):
            return
        began = self._clock()
        if (yield from self._one_tree(guard, progress)):
            yield from self._one_tree(guard, progress)      # catches what was pushed during the first
        # pushed_at has whole seconds, so a push just now could be followed by one with the same time.
        if pushed[0] and began - _time(pushed[0]) > timedelta(minutes=1):
            progress["pushed"] = pushed

    def _one_tree(self, guard: _Guard, progress: dict) -> Generator[SyncBatch, None, bool]:
        """False if there was nothing to do."""
        repo, run = guard.repo, progress.get("docs")
        files = self._old_tree(repo, run["tree"]) if run else None
        if run is None or files is None:
            run = {"after": "", "at": self._clock().isoformat()}
            try:
                files, run["tree"] = self._tree(repo, repo["default_branch"])
            except HttpError as e:
                gone = isinstance(e, Closed) and e.status == 404
                if e.status != 409 and not (gone and self._no_files(repo)):
                    raise
                files, run["tree"] = {}, EMPTY
        # Every batch carries the time this tree was current, however long ago the run began.
        read_at = _time(run["at"])
        bad = [p for p in progress.get("bad_docs", ()) if p in files]
        if run["tree"] == progress.get("tree") and not bad:
            progress.pop("docs", None)
            progress.pop("bad_docs", None)
            return False
        old = self._old_tree(repo, progress.get("tree")) or {}
        todo = [p for p in sorted(files) if p > run["after"] and (files[p] != old.get(p) or p in bad)]
        for i in range(0, len(todo), DOCS_PER_QUERY):
            batch, paths = SyncBatch(self.source, read_at), todo[i:i + DOCS_PER_QUERY]
            failed = self._add_documents(batch, repo, {p: files[p] for p in paths})
            progress["bad_docs"] = sorted(set(bad) - set(paths) | set(failed))
            bad = progress["bad_docs"]
            if update := guard.confirm():
                yield update
            progress["docs"] = run | {"after": paths[-1]}
            yield batch
        if update := guard.confirm():
            yield update
        progress["tree"] = run["tree"]
        progress.pop("docs", None)
        ids = frozenset(_doc(repo["id"], p) for p in files)
        yield SyncBatch(self.source, read_at, scans=[_scan(repo["id"], "doc", ids)])
        return not bad      # what failed just now can wait for the next sync

    def _read_files(self, repo: dict, files: dict[str, str]) -> dict[str, tuple[dict, dict]]:
        """The content and last commit of each path."""
        owner, name = repo["full_name"].split("/")
        variables: dict[str, Any] = {"owner": owner, "name": name,
                                     "branch": f"refs/heads/{repo['default_branch']}"}
        declared, blobs, dates = "", "", ""
        for i, (path, sha) in enumerate(files.items()):
            variables |= {f"o{i}": sha, f"p{i}": path}
            declared += f", $o{i}: GitObjectID!, $p{i}: String!"
            blobs += f" b{i}: object(oid: $o{i}) {{ ... on Blob {{ text isTruncated }} }}"
            dates += (f" h{i}: history(first: 1, path: $p{i}) {{ nodes {{ committedDate"
                      " author { user { databaseId login } } } }")
        found = self._graphql(
            f"query Files($owner: String!, $name: String!, $branch: String!{declared}) {{"
            f" repository(owner: $owner, name: $name) {{{blobs}"
            f" ref(qualifiedName: $branch) {{ target {{ ... on Commit {{{dates} }} }} }} }} }}",
            variables)["repository"]
        commits = (found["ref"] or {}).get("target") or {}
        return {path: (found[f"b{i}"],
                       next(iter((commits.get(f"h{i}") or {}).get("nodes") or ()), None))
                for i, path in enumerate(files)}

    def _add_documents(self, batch: SyncBatch, repo: dict, files: dict[str, str]) -> list[str]:
        """Returns the paths that could not be read."""
        found, bad = self._api.split(
            list(files), lambda part: self._read_files(repo, {p: files[p] for p in part}), self._alive)
        bad += [path for path, (blob, _) in found.items() if not blob]      # in the tree, but not given to us
        if bad:
            self._fail(f"{len(bad)} documents of github:repo:{repo['id']}", GraphQLError("no content", 200))
        for path, (blob, commit) in found.items():
            if not blob:
                continue
            if blob["text"] is None:        # binary
                batch.deleted_items.append(_doc(repo["id"], path))
                continue
            changed = _time(commit["committedDate"]) if commit else _time(repo["created_at"])
            author = ((commit or {}).get("author") or {}).get("user")
            if author:
                author = {"id": author["databaseId"], "login": author["login"]}
                batch.principals += self._principals([author])
            did, title = _doc(repo["id"], path), f"{path} in {repo['full_name']}"
            properties = _present(path=path, last_changed_by=_user(author["id"]) if author else None)
            body, cut = visible_markdown(blob["text"]) if is_markdown(path) else (blob["text"], False)
            if cut or blob["isTruncated"]:
                properties["truncated"] = True
            if path in CODEOWNERS:
                properties |= self._code_owners(batch, repo, did, blob["text"])
                title = f"Code owners of {repo['full_name']}"
            # GitHub gives a file's last commit cheaply, not its first, so both dates are the last change.
            batch.items.append(Item(
                did, self.source, f"github:repo:{repo['id']}", "document", title, body, changed, changed,
                None, f"{repo['html_url']}/blob/{repo['default_branch']}/{path}", None, None, properties))
        return bad

    def _code_owners(self, batch: SyncBatch, repo: dict, did: str, text: str) -> dict[str, Any]:
        """Owners we can name exactly become links from the file. The rules keep the others as written."""
        rules = parse_codeowners(text)
        names = list(dict.fromkeys(o.lower() for r in effective_rules(rules) for o in r["owners"]))
        teams: dict[str, dict] = {}
        if any("/" in n for n in names):
            org = repo["owner"]["login"].lower()
            try:
                teams = {f"@{org}/{t['slug']}".lower(): t
                         for t in self._list(f"repos/{repo['full_name']}/teams")}
            except HttpError as e:
                log.warning("GitHub: could not read teams of github:repo:%s%s", repo["id"], code(e))
        owners = []
        for name in names:
            if name in teams:
                team = teams[name]
                owners.append(f"github:team:{team['id']}")
                batch.principals.append(
                    Principal(owners[-1], self.source, "group", team["name"], is_member=False))
            elif name.removeprefix("@") in self._logins and name.startswith("@"):
                owners.append(self._logins[name[1:]])
        batch.links += [Link(did, "code_owned_by", o, "recorded", (did,)) for o in owners]
        return {"type": "codeowners", "rules": rules, "code_owners": owners}


class _Guard:
    """Confirms, after content was fetched and before it is stored, that the repository is still the same one
    and still as private as we recorded. A fetch can take an hour if it waits for a rate limit."""

    def __init__(self, run: _Run, repo: dict, read_at: datetime) -> None:
        self.run, self.repo, self.read_at = run, repo, read_at

    def confirm(self) -> SyncBatch | None:
        """A batch to apply first, if the readers had to be read again."""
        now = self.run._clock()
        try:
            repo = self.run._api.get(f"repos/{self.repo['full_name']}", cached=True).json()
        except HttpError as e:
            if e.status in GONE:
                raise Gone from e
            raise
        if repo["id"] != self.repo["id"]:       # the name now belongs to another repository
            raise Gone
        if _identity(repo) == _identity(self.repo) and now - self.read_at < ACL_AGE:
            return None
        container, users = self.run._container(repo, now)
        self.repo, self.read_at = repo, now
        return SyncBatch(_Run.source, now, containers=[container], principals=self.run._principals(users))


def _limited(response: httpx.Response) -> bool:
    if default_limited(response):
        return True
    if response.status_code == 200 and response.request.url.path.endswith("/graphql"):
        return any(e.get("type") == "RATE_LIMITED" for e in response.json().get("errors") or ())
    return False


def _author(review: dict) -> str | None:
    uid = (review["author"] or {}).get("databaseId")
    return _user(uid) if uid else None


def _scan(repo_id: Any, prefix: str, ids: frozenset[str] = frozenset()) -> Scan:
    return Scan(f"github:repo:{repo_id}", ids, include_replies=True, id_prefix=f"github:{prefix}:")


def _digest(rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]


def _doc(repo_id: Any, path: str) -> str:
    return f"github:doc:{repo_id}/{path}"


def _stamp(t: datetime | None) -> str | None:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def _present(**values: Any) -> dict[str, Any]:
    return {k: v for k, v in values.items() if v not in (None, [], False)}


def _dump(state: dict | None) -> str | None:
    return json.dumps(state, sort_keys=True) if state is not None else None
