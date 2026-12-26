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
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Collection, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from ..models import Acl, Container, Item, Link, Principal, Scan, SyncBatch
from .http import Api, HttpError, RateLimited, default_limited

log = logging.getLogger(__name__)

OVERLAP = timedelta(minutes=10)     # reread this much, in case GitHub's lists lag behind its writes
ACL_AGE = timedelta(minutes=5)      # during a long backfill, read the readers again after this
PAGE = 100
DOCS_PER_QUERY = 10
MAX_DOC_BYTES = 1_000_000
NOT_OURS = ("NOT_FOUND", "FORBIDDEN")     # GraphQL errors for a linked record this token cannot open
GONE = {404, 451}
MAX_FAILURES = 3        # repositories that may fail before the source itself is taken to be down
UNAVAILABLE = {403, 404, 409, 410, 451}     # 409: empty repository, 410: issues switched off

DOC_FOLDERS = {"doc", "docs", "documentation"}
VENDORED = {"node_modules", "vendor", "third_party"}
DOC_SUFFIXES = {"md", "mdx", "markdown", "rst", "txt", "adoc"}
EMPTY = "empty"         # stands for the tree of a repository without commits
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
    return bool(DOC_FOLDERS & set(folders)) and suffix in DOC_SUFFIXES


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

        def api(reserve: float) -> Api:
            return Api(base_url, self._auth, client=client, now=now, sleep=sleep, reserve=reserve,
                       limited=_limited)

        # A sweep reads as much as a backfill, so it must not hold up the light check either.
        self._content_api, self._sweep_api, self._access_api = api(0.1), api(0.1), api(0.0)

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "indexer"}

    def _run(self, api: Api) -> _Run:
        return _Run(api, self._now, self._include, self._token().startswith("ghs_"))

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None],
             reply_threads: Callable[[str], set[str]] | None = None) -> Iterator[SyncBatch]:
        return self._run(self._content_api).sync(cursor, incarnation)

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        return self._run(self._sweep_api if sweep else self._access_api).access(sweep)


class _Run:
    """One call of sync() or access(). It holds all changing state, so calls may run side by side."""
    source = GitHubConnector.source

    def __init__(self, api: Api, now: Callable[[], float], include: set[str], installation: bool) -> None:
        self._api, self._now, self._include, self._installation = api, now, include, installation
        self._org_groups: dict[str, str] = {}       # organisation login to the group of its members
        self._people: dict[int, Principal] = {}     # already sent
        self._logins: dict[str, str] = {}

    # Requests

    def _clock(self) -> datetime:
        return datetime.fromtimestamp(self._now(), UTC)

    def _graphql(self, query: str, variables: dict[str, Any], tolerate: Collection[str] = ()) -> dict:
        reply = self._api.post("graphql", {"query": query, "variables": variables}).json()
        kinds = {e.get("type", "unknown") for e in reply.get("errors") or ()}
        if kinds - set(tolerate) or reply.get("data") is None:
            raise GraphQLError(f"GraphQL failed: {', '.join(sorted(kinds)) or 'no data'}")
        return reply["data"]

    def _list(self, path: str, params: dict | None = None, key: str | None = None) -> list[dict]:
        rows: list[dict] = []
        for page in self._api.pages(path, {"per_page": PAGE, **(params or {})}):
            rows += page.json()[key] if key else page.json()
        return rows

    def _updated_since(self, path: str, since: datetime | None, **params: str) -> Iterator[list[dict]]:
        """Pages in order of update. Each page starts from the last time seen, not from a page number, because
        an item updated while we read moves to the end and would push its neighbours past a page border."""
        def read(number: int) -> httpx.Response:
            return self._api.get(path, {"sort": "updated", "direction": "asc", "per_page": PAGE,
                                        "page": number, "since": _stamp(since), **params})

        page, restarts, before = 1, 0, []
        while True:
            response = read(page)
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
                log.warning("members of a GitHub organisation could not be read: %s", e)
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
            log.warning("verified emails of a GitHub organisation could not be read: %s", e)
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
            complete = True
        except HttpError as e:
            log.warning("readers of repository %s could not be read: %s", repo["id"], e)
            users, complete = [], False
        readers = {_user(u["id"]) for u in users if (u.get("permissions") or {}).get("pull") is True}
        public = repo.get("private") is False and repo.get("visibility", "public") == "public"
        if public:
            readers |= set(self._org_groups.values())
        acl = Acl("members" if public else "restricted", frozenset(readers), read_at, complete)
        return (Container(f"github:repo:{repo['id']}", self.source, "repository", repo["full_name"], acl,
                          repo["html_url"]), users)

    def _access(self, repos: dict[str, tuple[dict, datetime]], state: dict | None = None
                ) -> Iterator[SyncBatch]:
        """Batches that settle who can read what. Fills `repos` with each repository and when it was read."""
        read_at = self._clock()
        listed = {str(r["id"]): r for r in self._repositories()}
        if state is not None:
            state["repos"] = {k: v for k, v in state["repos"].items() if k in listed}
        yield SyncBatch(self.source, read_at, _dump(state),
                        all_containers=frozenset(f"github:repo:{i}" for i in listed))
        users: list[dict] = []
        for rid, repo in listed.items():
            container, readers = self._container(repo, read_at)
            repos[rid] = repo, read_at
            users += readers
            yield SyncBatch(self.source, read_at, containers=[container])
        # Readers are asked for by name. If a name changed hands meanwhile, they belong to another repository.
        read_at = self._clock()
        again = {str(r["id"]): r for r in self._repositories()}
        for rid in listed.keys() - again.keys():
            del repos[rid]
            yield SyncBatch(self.source, read_at, deleted_containers=[f"github:repo:{rid}"])
        for rid, repo in again.items():
            if rid not in listed or _identity(repo) != _identity(listed[rid]):
                container, readers = self._container(repo, read_at)
                repos[rid] = repo, read_at
                users += readers
                yield SyncBatch(self.source, read_at, containers=[container])
        yield from self._people_batches(users)

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        """The sweep covers issues and comments. sync() lists documents in full whenever they change."""
        repos: dict[str, tuple[dict, datetime]] = {}
        yield from self._access(repos)
        failure: HttpError | None = None
        for repo, read_at in repos.values() if sweep else ():
            guard = _Guard(self, repo, read_at)
            for prefix, ids_of in (("issue", self._issue_ids), ("comment", self._comment_ids),
                                   ("review_comment", self._review_comment_ids),
                                   ("review", self._review_ids)):
                observed = self._clock()
                try:
                    ids = frozenset(ids_of(repo))
                    if update := guard.confirm():
                        yield update
                except RateLimited:
                    raise
                except Gone:
                    break
                except HttpError as e:
                    if e.status == 401:
                        raise
                    # sync() deals with a list that is closed to us; anything else is reported at the end.
                    failure = failure or (None if e.status in UNAVAILABLE else e)
                    log.warning("a list of repository %s could not be read in full: %s", repo["id"], e)
                    continue
                yield SyncBatch(self.source, observed, scans=[_scan(repo["id"], prefix, ids)])
        if failure:
            raise failure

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

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None]) -> Iterator[SyncBatch]:
        """The cursor holds, per repository, the last update time seen in each list, the last file tree, and
        the incarnation of the stored container these belong to."""
        state = json.loads(cursor) if cursor else {"v": 1, "repos": {}}
        repos: dict[str, tuple[dict, datetime]] = {}
        yield from self._access(repos, state)
        failures: list[HttpError] = []
        for rid, (repo, read_at) in repos.items():
            progress = state["repos"].setdefault(rid, {})
            # Titles, keys and URLs contain the name, so a renamed repository is read again too.
            basis = {"name": repo["full_name"], "incarnation": incarnation(f"github:repo:{rid}")}
            if progress.get("basis") != basis:
                progress.clear()
                progress["basis"] = basis
            try:
                for batch in self._content(_Guard(self, repo, read_at), progress):
                    batch.cursor = _dump(state)
                    yield batch
            except Gone:
                state["repos"].pop(rid, None)
                yield SyncBatch(self.source, self._clock(), _dump(state),
                                deleted_containers=[f"github:repo:{rid}"])
            except RateLimited:
                raise
            except HttpError as e:
                log.warning("repository %s could not be read: %s", rid, e)
                if e.status in UNAVAILABLE:
                    continue
                failures.append(e)
                if e.status == 401 or len(failures) == MAX_FAILURES:
                    raise
        if failures:        # the others are up to date, but the caller must know that this sync was not whole
            raise failures[0]

    def _content(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        for prefix, stream in (("issue", self._issues), ("comment", self._comments),
                               ("review_comment", self._review_comments), ("doc", self._documents)):
            observed = self._clock()
            try:
                yield from stream(guard, progress)
            except GraphQLError as e:       # the cursor has not passed this page: read it next time
                log.warning("a page of repository %s could not be read: %s", guard.repo["id"], e)
            except HttpError as e:
                if e.status not in UNAVAILABLE:
                    raise
                if update := guard.confirm():
                    yield update
                # The repository is there but this list is closed, such as issues switched off. We can not
                # learn any more what is deleted from it, so drop what we have, and read it all if it reopens.
                log.warning("a list of repository %s is closed: %s", guard.repo["id"], e)
                for name in {"issue": ("issues", "retry"), "comment": ("comments",),
                             "review_comment": ("review_comments",), "doc": ("tree", "docs")}[prefix]:
                    progress.pop(name, None)
                scans = [_scan(guard.repo["id"], prefix)]
                if prefix == "issue":       # reviews are read with their pull request
                    scans.append(_scan(guard.repo["id"], "review"))
                yield SyncBatch(self.source, observed, scans=scans)

    def _changed(self, guard: _Guard, progress: dict, name: str, path: str,
                 add: Callable[[SyncBatch, dict, list[dict]], None], **params: str) -> Iterator[SyncBatch]:
        since = _time(progress[name]) - OVERLAP if name in progress else None
        pages = self._updated_since(f"repos/{guard.repo['full_name']}/{path}", since, **params)
        while True:
            batch = SyncBatch(self.source, self._clock())
            rows = next(pages, None)
            if rows is None:
                return
            if rows:
                add(batch, guard.repo, rows)
                if update := guard.confirm():
                    yield update
                progress[name] = max(progress.get(name, ""), rows[-1]["updated_at"])
                yield batch

    def _issues(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        def add(batch: SyncBatch, repo: dict, rows: list[dict]) -> None:
            details: dict[str, dict] = {}
            for i in range(0, len(rows), 50):
                ids = [x["node_id"] for x in rows[i:i + 50]]
                data = self._graphql(NODES, {"ids": ids}, tolerate=NOT_OURS)
                details |= {n["id"]: n for n in data["nodes"] if n and "id" in n}
            retry = progress.setdefault("retry", {})
            for row in rows:
                number = str(row["number"])
                if row["node_id"] in details:
                    retry.pop(number, None)
                else:       # reviews and links are missing: ask again on the next syncs, but not for ever
                    retry[number] = retry.get(number, 0) + 1
                    if retry[number] > 5:
                        del retry[number]
                self._add_issue(batch, repo, row, details.get(row["node_id"], {}))

        if progress.get("retry"):
            batch, rows = SyncBatch(self.source, self._clock()), []
            for number in list(progress["retry"]):
                try:
                    row = self._api.get(f"repos/{guard.repo['full_name']}/issues/{number}").json()
                except HttpError as e:
                    if e.status not in GONE | {410}:
                        raise
                    row = None
                if row and row["html_url"].startswith(guard.repo["html_url"] + "/"):
                    rows.append(row)
                else:       # deleted, or moved to another repository
                    del progress["retry"][number]
                    batch.deleted_items.append(_issue(guard.repo["id"], number))
            if rows:
                add(batch, guard.repo, rows)
            if update := guard.confirm():
                yield update
            yield batch
        yield from self._changed(guard, progress, "issues", "issues", add, state="all")

    def _add_issue(self, batch: SyncBatch, repo: dict, row: dict, more: dict) -> None:
        rid, iid = repo["id"], _issue(repo["id"], row["number"])
        key = f"{repo['full_name']}#{row['number']}"
        pull = row.get("pull_request")
        assignees = [u for u in row.get("assignees") or [row.get("assignee")] if u]
        batch.principals += self._principals([row["user"], *assignees])
        reviews = [r for r in self._all_reviews(more) if _shown(r)]
        properties = _present(
            key=key, assignee=_user(assignees[0]["id"]) if assignees else None,
            assignees=[_user(u["id"]) for u in assignees] if len(assignees) > 1 else None,
            labels=[x if isinstance(x, str) else x["name"] for x in row.get("labels") or ()],
            milestone=(row.get("milestone") or {}).get("title"), draft=row.get("draft"),
            state_reason=row.get("state_reason"), closed_at=row.get("closed_at"),
            merged_at=(pull or {}).get("merged_at"),
            reviews=[_present(by=_author(r), state=r["state"].lower(), at=r["submittedAt"]) for r in reviews])
        batch.items.append(Item(
            iid, self.source, f"github:repo:{rid}", "pull_request" if pull else "issue", row["title"],
            row.get("body") or "", _time(row["created_at"]), _time(row["updated_at"]),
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
                batch.items.append(Item(
                    _review_id(r["url"]), self.source, f"github:repo:{rid}", "comment", f"Review of {key}",
                    r["body"], _time(r["submittedAt"]), _time(r["updatedAt"]), _author(r), r["url"], iid,
                    r["state"].lower(), {"type": "review"}))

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
        def add(batch: SyncBatch, repo: dict, rows: list[dict]) -> None:
            for row in rows:
                self._add_comment(batch, repo, row, f"github:comment:{row['id']}", row["issue_url"],
                                  "Comment on", {"type": "comment"})

        return self._changed(guard, progress, "comments", "issues/comments", add)

    def _review_comments(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        def add(batch: SyncBatch, repo: dict, rows: list[dict]) -> None:
            for row in rows:
                reply = row.get("in_reply_to_id")
                self._add_comment(batch, repo, row, f"github:review_comment:{row['id']}",
                                  row["pull_request_url"], f"Comment on {row['path']} in",
                                  _present(type="review_comment", path=row["path"], line=row.get("line"),
                                           in_reply_to=f"github:review_comment:{reply}" if reply else None))

        return self._changed(guard, progress, "review_comments", "pulls/comments", add)

    def _add_comment(self, batch: SyncBatch, repo: dict, row: dict, cid: str, parent_url: str, prefix: str,
                     properties: dict) -> None:
        number, author = parent_url.rsplit("/", 1)[-1], row["user"]
        batch.principals += self._principals([author])
        batch.items.append(Item(
            cid, self.source, f"github:repo:{repo['id']}", "comment",
            f"{prefix} {repo['full_name']}#{number}", row.get("body") or "",
            _time(row["created_at"]), _time(row["updated_at"]), _user(author["id"]) if author else None,
            row["html_url"], _issue(repo["id"], number), None, properties))

    # Files

    def _tree(self, repo: dict, ref: str) -> tuple[dict[str, str], str]:
        """The hash of every document by path, and the tree's own id."""
        def read(ref: str, folder: str) -> tuple[list[dict], str]:
            path = f"repos/{repo['full_name']}/git/trees/{ref}"
            tree = self._api.get(path, {"recursive": 1}).json()
            if not tree["truncated"]:
                return [e | {"path": folder + e["path"]} for e in tree["tree"]], tree["sha"]
            tree = self._api.get(path).json()       # too large in one piece: go folder by folder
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

    def _old_tree(self, repo: dict, sha: str | None) -> dict[str, str] | None:
        """None if it is gone, as after a force push."""
        if sha == EMPTY:
            return {}
        try:
            return self._tree(repo, sha)[0] if sha else None
        except HttpError as e:
            if e.status not in UNAVAILABLE | {422}:
                raise
            return None

    def _documents(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        for _ in range(2):      # the second time catches what was pushed during the first
            yield from self._one_tree(guard, progress)

    def _one_tree(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        repo, run = guard.repo, progress.get("docs")
        files = self._old_tree(repo, run["tree"]) if run else None
        if run is None or files is None:
            run = {"after": "", "at": self._clock().isoformat()}
            try:
                files, run["tree"] = self._tree(repo, repo["default_branch"])
            except HttpError as e:
                if e.status != 409:
                    raise
                files, run["tree"] = {}, EMPTY
        # Every batch carries the time this tree was current, however long ago the run began.
        read_at = _time(run["at"])
        if run["tree"] == progress.get("tree"):
            progress.pop("docs", None)
            return
        old = self._old_tree(repo, progress.get("tree")) or {}
        todo = [p for p in sorted(files) if p > run["after"] and files[p] != old.get(p)]
        for i in range(0, len(todo), DOCS_PER_QUERY):
            batch, paths = SyncBatch(self.source, read_at), todo[i:i + DOCS_PER_QUERY]
            self._add_documents(batch, repo, {p: files[p] for p in paths})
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

    def _add_documents(self, batch: SyncBatch, repo: dict, files: dict[str, str]) -> None:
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
        for i, path in enumerate(files):
            blob = found[f"b{i}"]
            if not blob or blob["text"] is None:      # binary
                batch.deleted_items.append(_doc(repo["id"], path))
                continue
            commit = next(iter((commits.get(f"h{i}") or {}).get("nodes") or ()), None)
            changed = _time(commit["committedDate"]) if commit else _time(repo["created_at"])
            author = ((commit or {}).get("author") or {}).get("user")
            if author:
                author = {"id": author["databaseId"], "login": author["login"]}
                batch.principals += self._principals([author])
            did, title = _doc(repo["id"], path), f"{path} in {repo['full_name']}"
            properties = _present(path=path, last_changed_by=_user(author["id"]) if author else None)
            if blob["isTruncated"]:
                properties["truncated"] = True
            if path in CODEOWNERS:
                properties |= self._code_owners(batch, repo, did, blob["text"])
                title = f"Code owners of {repo['full_name']}"
            # GitHub gives a file's last commit cheaply, not its first, so both dates are the last change.
            batch.items.append(Item(
                did, self.source, f"github:repo:{repo['id']}", "document", title, blob["text"],
                changed, changed,
                None, f"{repo['html_url']}/blob/{repo['default_branch']}/{path}", None, None, properties))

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
                log.warning("teams of repository %s could not be read: %s", repo["id"], e)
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
            repo = self.run._api.get(f"repos/{self.repo['full_name']}").json()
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


def _doc(repo_id: Any, path: str) -> str:
    return f"github:doc:{repo_id}/{path}"


def _stamp(t: datetime | None) -> str | None:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def _present(**values: Any) -> dict[str, Any]:
    return {k: v for k, v in values.items() if v not in (None, [], False)}


def _dump(state: dict | None) -> str | None:
    return json.dumps(state, sort_keys=True) if state is not None else None
