"""GitHub: repositories as containers, with issues, pull requests, reviews, comments and written documents.

Who may read a repository here
- Private and internal: exactly the people in the collaborators endpoint, which already includes teams, child
  teams, organisation defaults and owners. An internal repository may be readable by more people at GitHub
  than the endpoint lists. They get nothing here, because we cannot confirm it.
- Public: every member of the organisations we index, plus the listed collaborators. Anyone on the internet
  can open it, so this never shows more than GitHub does. If the collaborator list cannot be read, even a
  public repository is hidden, so that there is one rule for every repository.

Credentials: an app installation token (pass a function that returns a current one, since they last an hour)
or a fine-grained personal token. Needs read access to Metadata, Contents, Issues and Pull requests, and to
organisation Members. The collaborators endpoint also requires that the token's own user has write access;
without it the repository stays hidden.

People are matched by email only when GitHub reports an address on a domain the organisation has verified.
The public profile address is ignored. Everyone else needs an administrator's link.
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
ACL_AGE = 300.0                     # seconds; during a long backfill, check the readers again after this
PAGE = 100
DOCS_PER_QUERY = 10
MAX_DOC_BYTES = 1_000_000
NOT_OURS = ("NOT_FOUND", "FORBIDDEN")     # GraphQL errors for a linked record this token cannot open
GONE = {404, 451}
UNAVAILABLE = {403, 404, 409, 410, 451}     # 409: empty repository, 410: issues switched off

DOC_FOLDERS = {"doc", "docs", "documentation"}
VENDORED = {"node_modules", "vendor", "third_party"}
DOC_SUFFIXES = {"md", "mdx", "markdown", "rst", "txt", "adoc"}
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

        self._content_api, self._access_api = api(0.1), api(0.0)

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "indexer"}

    def _run(self, api: Api) -> _Run:
        return _Run(api, self._now, self._include, self._token().startswith("ghs_"))

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None]) -> Iterator[SyncBatch]:
        return self._run(self._content_api).sync(cursor, incarnation)

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        return self._run(self._access_api).access(sweep)


class _Run:
    """One call of sync() or access(). It holds all changing state, so calls may run side by side."""
    source = GitHubConnector.source

    def __init__(self, api: Api, now: Callable[[], float], include: set[str], installation: bool) -> None:
        self._api, self._now, self._include, self._installation = api, now, include, installation
        self._members: set[int] = set()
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
        page = 1
        while True:
            rows = self._api.get(path, {"sort": "updated", "direction": "asc", "per_page": PAGE,
                                        "page": page, "since": _stamp(since), **params}).json()
            yield rows
            if len(rows) < PAGE:
                return
            # One second back, since many items can share a second. If that is no progress, turn the page.
            next_since = _time(rows[-1]["updated_at"]) - timedelta(seconds=1)
            if since is None or next_since > since:
                since, page = next_since, 1
            else:
                page += 1

    # Containers and readers

    def _repositories(self) -> list[dict]:
        if self._installation:
            repos = self._list("installation/repositories", key="repositories")
        else:
            repos = self._list("user/repos")
        if self._include:
            repos = [r for r in repos
                     if {r["full_name"].lower(), r["owner"]["login"].lower()} & self._include]
        return repos

    def _load_members(self, repos: list[dict]) -> list[Principal]:
        emails: dict[int, str] = {}
        users: list[dict] = []
        for org in sorted({r["owner"]["login"] for r in repos if r["owner"]["type"] == "Organization"}):
            try:
                found = self._list(f"orgs/{org}/members")
            except HttpError as e:
                log.warning("members of a GitHub organisation could not be read: %s", e)
                continue
            self._members |= {u["id"] for u in found}
            users += found
            emails |= self._emails(org, found)
        return self._principals(users, emails)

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
        """The users not sent yet in this run. Authors from outside the company count as non-members."""
        new = []
        for u in users:
            if not u or u.get("id") is None or u["id"] in self._people:
                continue
            email = (emails or {}).get(u["id"])
            p = Principal(_user(u["id"]), self.source, "user", u["login"], email, email is not None,
                          is_member=u["id"] in self._members)
            self._people[u["id"]] = p
            self._logins[u["login"].lower()] = p.id
            new.append(p)
        return new

    def _container(self, repo: dict) -> tuple[Container, list[Principal]]:
        observed = self._clock()
        try:
            users = self._list(f"repos/{repo['full_name']}/collaborators", {"affiliation": "all"})
            complete = True
        except HttpError as e:
            log.warning("readers of repository %s could not be read: %s", repo["id"], e)
            users, complete = [], False
        readers = [u for u in users if u.get("permissions", {}).get("pull", True)]
        public = repo.get("private") is False and repo.get("visibility", "public") == "public"
        acl = Acl("members" if public else "restricted", frozenset(_user(u["id"]) for u in readers),
                  observed, complete)
        return (Container(f"github:repo:{repo['id']}", self.source, "repository", repo["full_name"], acl,
                          repo["html_url"]), self._principals(users))

    def _access(self, state: dict | None = None) -> Iterator[tuple[SyncBatch, dict | None]]:
        """Batches that settle who can read what, each with the repository it is about."""
        observed = self._clock()
        repos = self._repositories()
        ids = {str(r["id"]) for r in repos}
        if state is not None:
            state["repos"] = {k: v for k, v in state["repos"].items() if k in ids}
        yield SyncBatch(self.source, observed, _dump(state), principals=self._load_members(repos),
                        all_containers=frozenset(f"github:repo:{i}" for i in ids)), None
        for repo in repos:
            container, people = self._container(repo)
            yield SyncBatch(self.source, container.acl.observed_at, containers=[container],
                            principals=people), repo

    def access(self, sweep: bool = True) -> Iterator[SyncBatch]:
        repos = []
        for batch, repo in self._access():
            yield batch
            if repo:
                repos.append(repo)
        for repo in repos if sweep else ():
            observed = self._clock()
            try:
                ids = self._item_ids(repo)
            except RateLimited:
                raise
            except HttpError as e:
                log.warning("repository %s could not be listed in full: %s", repo["id"], e)
                continue
            if ids is not None:
                scan = Scan(f"github:repo:{repo['id']}", frozenset(ids), include_replies=True)
                yield SyncBatch(self.source, observed, scans=[scan])

    def _item_ids(self, repo: dict) -> set[str] | None:
        """Every item id sync() would produce for a repository, or None if that cannot be known."""
        rid, base = repo["id"], f"repos/{repo['full_name']}"
        ids: set[str] = set()
        for rows in self._updated_since(f"{base}/issues", None, state="all"):
            ids |= {_issue(rid, r["number"]) for r in rows}
        for path, prefix in ("issues/comments", "comment"), ("pulls/comments", "review_comment"):
            for rows in self._updated_since(f"{base}/{path}", None):
                ids |= {f"github:{prefix}:{r['id']}" for r in rows}
        owner, name = repo["full_name"].split("/")
        after = None
        while True:
            data = self._graphql(REVIEW_IDS, {"owner": owner, "name": name, "after": after})
            prs = data["repository"]["pullRequests"]
            for pr in prs["nodes"]:
                ids |= {_review_id(r["url"]) for r in self._all_reviews(pr) if _shown(r) and r["body"]}
            if not prs["pageInfo"]["hasNextPage"]:
                break
            after = prs["pageInfo"]["endCursor"]
        try:
            files, complete, _ = self._tree(repo, repo["default_branch"])
        except HttpError as e:
            if e.status != 409:
                raise
            files, complete = {}, True
        return ids | {_doc(rid, p) for p in files} if complete else None

    # Content

    def sync(self, cursor: str | None, incarnation: Callable[[str], int | None]) -> Iterator[SyncBatch]:
        """The cursor holds, per repository, the last update time seen in each list, the last file tree, and
        the incarnation of the stored container these belong to."""
        state = json.loads(cursor) if cursor else {"v": 1, "repos": {}}
        repos = []
        for batch, repo in self._access(state):
            yield batch
            if repo:
                repos.append((repo, batch.observed_at.timestamp()))
        for repo, checked in repos:
            rid = str(repo["id"])
            progress = state["repos"].setdefault(rid, {})
            # Titles, keys and URLs contain the name, so a renamed repository is read again too.
            basis = {"name": repo["full_name"], "incarnation": incarnation(f"github:repo:{rid}")}
            if progress.get("basis") != basis:
                progress.clear()
                progress["basis"] = basis
            guard = _Guard(self, repo, checked)
            try:
                for stream in (self._issues, self._comments, self._review_comments, self._documents):
                    try:
                        for batch in stream(guard, progress):
                            batch.cursor = _dump(state)
                            yield batch
                    except HttpError as e:
                        if e.status not in UNAVAILABLE and not isinstance(e, GraphQLError):
                            raise
                        guard.check()       # the repository itself may be gone
                        log.warning("part of repository %s could not be read: %s", rid, e)
            except Gone:
                state["repos"].pop(rid, None)
                yield SyncBatch(self.source, self._clock(), _dump(state),
                                deleted_containers=[f"github:repo:{rid}"])

    def _changed(self, guard: _Guard, progress: dict, name: str, path: str,
                 add: Callable[[SyncBatch, dict, list[dict]], None], **params: str) -> Iterator[SyncBatch]:
        since = _time(progress[name]) - OVERLAP if name in progress else None
        pages = self._updated_since(f"repos/{guard.repo['full_name']}/{path}", since, **params)
        while True:
            batch = guard.batch()
            rows = next(pages, None)
            if rows:
                add(batch, guard.repo, rows)
                progress[name] = max(progress.get(name, ""), rows[-1]["updated_at"])
            if rows or batch.containers:
                yield batch
            if rows is None:
                return

    def _issues(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        return self._changed(guard, progress, "issues", "issues", self._add_issues, state="all")

    def _add_issues(self, batch: SyncBatch, repo: dict, rows: list[dict]) -> None:
        details: dict[str, dict] = {}
        for i in range(0, len(rows), 50):
            data = self._graphql(NODES, {"ids": [r["node_id"] for r in rows[i:i + 50]]}, tolerate=NOT_OURS)
            details |= {n["id"]: n for n in data["nodes"] if n and "id" in n}
        for row in rows:
            self._add_issue(batch, repo, row, details.get(row["node_id"], {}))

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
        for node in (more.get("closingIssuesReferences") or {}).get("nodes") or ():
            if node:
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

    def _tree(self, repo: dict, ref: str) -> tuple[dict[str, dict], bool, str]:
        """Documents by path, whether that is all of them, and the tree's own id."""
        tree = self._api.get(f"repos/{repo['full_name']}/git/trees/{ref}", {"recursive": 1}).json()
        files = {e["path"]: e for e in tree["tree"]
                 if e["type"] == "blob" and e["mode"] != "120000" and e.get("size", 0) <= MAX_DOC_BYTES}
        wanted = {p: e for p, e in files.items() if is_document(p)}
        if owners := next((p for p in CODEOWNERS if p in files), None):
            wanted[owners] = files[owners]
        return wanted, not tree["truncated"], tree["sha"]

    def _documents(self, guard: _Guard, progress: dict) -> Iterator[SyncBatch]:
        repo, running = guard.repo, progress.get("docs")
        old: dict[str, dict] = {}
        old_known = "tree" not in progress
        if progress.get("tree"):
            try:
                old, old_known, _ = self._tree(repo, progress["tree"])
            except HttpError as e:
                if e.status not in UNAVAILABLE | {422}:
                    raise       # the old tree was removed by a force push: read every file again
        files, complete, sha = None, False, ""
        if running:
            try:
                files, complete, sha = self._tree(repo, running["tree"])
            except HttpError as e:
                if e.status not in UNAVAILABLE | {422}:
                    raise
        if files is None:
            running = None
            files, complete, sha = self._tree(repo, repo["default_branch"])
        if sha == progress.get("tree"):
            progress.pop("docs", None)
            return
        done = (running or {}).get("after") or ""
        todo = [p for p in sorted(files) if p > done and files[p]["sha"] != old.get(p, {}).get("sha")]
        removed = [_doc(repo["id"], p) for p in old if p not in files] if complete and old_known else []
        if removed:
            batch = guard.batch()
            batch.deleted_items = removed
            yield batch
        for i in range(0, len(todo), DOCS_PER_QUERY):
            batch, paths = guard.batch(), todo[i:i + DOCS_PER_QUERY]
            self._add_documents(batch, repo, {p: files[p]["sha"] for p in paths})
            progress["docs"] = {"tree": sha, "after": paths[-1]}
            yield batch
        progress["tree"] = sha
        progress.pop("docs", None)
        yield guard.batch()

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
            did, properties, title = _doc(repo["id"], path), {"path": path}, f"{path} in {repo['full_name']}"
            if blob["isTruncated"]:
                properties["truncated"] = True
            if path in CODEOWNERS:
                properties |= self._code_owners(batch, repo, did, blob["text"])
                title = f"Code owners of {repo['full_name']}"
            # GitHub gives a file's last commit cheaply, not its first, so both dates are the last change.
            batch.items.append(Item(
                did, self.source, f"github:repo:{repo['id']}", "document", title, blob["text"],
                changed, changed,
                _user(author["id"]) if author else None,
                f"{repo['html_url']}/blob/{repo['default_branch']}/{path}", None, None, properties))

    def _code_owners(self, batch: SyncBatch, repo: dict, did: str, text: str) -> dict[str, Any]:
        """Owners we can name exactly become links from the file. The rules keep the others as written."""
        rules = parse_codeowners(text)
        names = list(dict.fromkeys(o.lower() for r in rules for o in r["owners"]))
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
    """Keeps a repository's readers fresh while its content is read, so that text written after a repository
    went private does not arrive under the old, wider list."""

    def __init__(self, run: _Run, repo: dict, checked: float) -> None:
        self.run, self.repo, self.checked = run, repo, checked

    def batch(self) -> SyncBatch:
        batch = SyncBatch(GitHubConnector.source, self.run._clock())
        if self.run._now() - self.checked > ACL_AGE:
            self.check()
            container, people = self.run._container(self.repo)
            batch.containers, batch.principals = [container], people
            self.checked = container.acl.observed_at.timestamp()
        return batch

    def check(self) -> None:
        try:
            repo = self.run._api.get(f"repos/{self.repo['full_name']}").json()
        except HttpError as e:
            if e.status in GONE:
                raise Gone from e
            raise
        if repo["id"] != self.repo["id"]:       # the name now belongs to another repository
            raise Gone
        self.repo = repo


def _limited(response: httpx.Response) -> bool:
    if default_limited(response):
        return True
    if response.status_code == 200 and response.request.url.path.endswith("/graphql"):
        return any(e.get("type") == "RATE_LIMITED" for e in response.json().get("errors") or ())
    return False


def _author(review: dict) -> str | None:
    uid = (review["author"] or {}).get("databaseId")
    return _user(uid) if uid else None


def _doc(repo_id: Any, path: str) -> str:
    return f"github:doc:{repo_id}/{path}"


def _stamp(t: datetime | None) -> str | None:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def _present(**values: Any) -> dict[str, Any]:
    return {k: v for k, v in values.items() if v not in (None, [], False)}


def _dump(state: dict | None) -> str | None:
    return json.dumps(state, sort_keys=True) if state is not None else None
