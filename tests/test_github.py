"""The GitHub connector against a fake server built from GitHub's published example responses.
Nothing here has run against a live account."""
from __future__ import annotations

import copy
import hashlib
import json
import random
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from connector_store import MiniStore

from indexer.connectors import github
from indexer.connectors.github import (
    GitHubConnector,
    add_number,
    effective_rules,
    is_document,
    parse_codeowners,
)
from indexer.connectors.http import HttpError
from indexer.ports import Unfinished

SHAPES = {p.stem: json.loads(p.read_text(encoding="utf-8"))
          for p in (Path(__file__).parent / "fixtures" / "github").glob("*.json")}
API = "https://api.github.com"
START = 1_780_000_000


class Crash(Exception):
    """The worker dies here."""


def shape(name: str, /, **values) -> dict:
    return copy.deepcopy(SHAPES[name]) | values


class GitHub:
    def __init__(self) -> None:
        self.time = float(START)
        self.repos: dict[int, dict] = {}
        self.orgs: dict[str, list[str]] = {"acme": ["asha", "ben", "olu"]}
        self.ids = {n: i for i, n in enumerate(["asha", "ben", "olu", "cleo", "outsider", "gus"], 1)}
        self.emails = {"asha": ["asha@acme.test"], "ben": ["ben@acme.test"]}
        self.next_id = 5_000_000_000
        self.replies: list[tuple[str, object]] = []     # (path pattern, response, exception or function)
        self.log: list[str] = []
        self.counted: list[str] = []        # requests that use up the hourly limit
        self.uncounted_issues = 0       # GitHub counts these too, but never lists them
        self.token = "github_pat_x"
        self.review_page = 100
        self.truncate = False       # GitHub cuts long recursive trees

    # What people do at GitHub

    def tick(self, seconds: float = 60) -> str:
        self.time += seconds
        return self.stamp()

    def stamp(self) -> str:
        return datetime.fromtimestamp(self.time, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def user(self, name: str) -> dict:
        return shape("user", login=name, id=self.ids[name], node_id=f"U_{name}")

    def repo(self, rid: int, name: str, private: bool, readers: list[str]) -> dict:
        full = f"acme/{name}"
        r = {"json": shape("repository", id=rid, node_id=f"R_{rid}", name=name, full_name=full,
                           private=private, visibility="private" if private else "public",
                           default_branch="main", html_url=f"https://github.com/{full}",
                           owner=self.user("asha") | {"login": "acme", "type": "Organization"}),
             "readers": readers, "issues": {}, "comments": {}, "review_comments": {}, "files": {},
             "trees": {}, "teams": [], "more": {}}
        self.repos[rid] = r
        return r

    def issue(self, rid: int, number: int, title: str, body: str = "", by: str = "asha", pull: bool = False,
              **values) -> dict:
        repo, now = self.repos[rid], self.tick()
        full = repo["json"]["full_name"]
        kind = "pull" if pull else "issues"
        row = shape("issue", id=self.new_id(), number=number, node_id=f"I_{rid}_{number}", title=title,
                    body=body, user=self.user(by), created_at=now, updated_at=now, assignee=None,
                    assignees=[], labels=[], milestone=None, state="open",
                    url=f"{API}/repos/{full}/issues/{number}",
                    html_url=f"https://github.com/{full}/{kind}/{number}") | values
        if pull:
            row["pull_request"]["merged_at"] = None
        else:
            row.pop("pull_request")
        repo["issues"][number] = row
        repo["more"][number] = {"closes": [], "reviews": [], "blocked_by": [], "parent": None,
                                "duplicate": None}
        return row

    def comment(self, rid: int, number: int, body: str, by: str = "ben", review: bool = False) -> int:
        repo, now, cid = self.repos[rid], self.tick(), self.new_id()
        full = repo["json"]["full_name"]
        values = {"id": cid, "body": body, "user": self.user(by), "created_at": now, "updated_at": now,
                  "html_url": f"https://github.com/{full}/issues/{number}#issuecomment-{cid}"}
        if review:
            repo["review_comments"][cid] = shape(
                "review_comment", pull_request_url=f"{API}/repos/{full}/pulls/{number}", **values)
        else:
            repo["comments"][cid] = shape(
                "comment", issue_url=f"{API}/repos/{full}/issues/{number}", **values)
        return cid

    def review(self, rid: int, number: int, body: str, state: str = "APPROVED", by: str = "ben") -> int:
        now, vid = self.tick(), self.new_id()
        self.repos[rid]["issues"][number]["updated_at"] = now
        self.repos[rid]["more"][number]["reviews"].append({
            "body": body, "state": state, "submittedAt": now, "updatedAt": now,
            "url": f"https://github.com/x/pull/{number}#pullrequestreview-{vid}",
            "author": {"login": by, "databaseId": self.ids[by]}})
        return vid

    def new_id(self) -> int:
        self.next_id += 1
        return self.next_id

    # The server

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def connector(self, **options) -> GitHubConnector:
        return GitHubConnector(self.token, self.client(), now=lambda: self.time, sleep=self.sleep, **options)

    def sleep(self, seconds: float) -> None:
        self.time += seconds

    def handle(self, request: httpx.Request) -> httpx.Response:
        for repo in self.repos.values():        # somebody pushed since the last request
            if (files := json.dumps(repo["files"])) != repo.get("pushed"):
                repo["pushed"], repo["json"]["pushed_at"] = files, self.stamp()
        self.log.append(request.url.path)
        response = self.answer(request)
        tag = f'"{sha(response.text + response.headers.get("link", ""))}"'
        if response.status_code == 200 and request.method == "GET":
            response.headers["ETag"] = tag
            if request.headers.get("if-none-match") == tag:
                return httpx.Response(304)
        if request.url.path != "/rate_limit":
            self.counted.append(request.url.path)
        return response

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        for i, (pattern, reply) in enumerate(self.replies):
            if re.search(pattern, path):
                if callable(reply):
                    reply = reply(request)
                    if reply is None:
                        continue
                else:
                    self.replies.pop(i)
                if isinstance(reply, Exception):
                    raise reply
                return reply
        if request.headers["authorization"] != f"Bearer {self.token}":
            return httpx.Response(401, json={"message": "Bad credentials"})
        if path == "/graphql":
            return self.graphql(json.loads(request.content))
        q = request.url.params
        if path == "/rate_limit":
            return httpx.Response(200, json={})
        if path == "/user/repos":
            return self.page(request, [r["json"] for r in self.repos.values()])
        if path == "/installation/repositories":
            rows = [r["json"] for r in self.repos.values()]
            return httpx.Response(200, json={"total_count": len(rows), "repositories": rows})
        if m := re.fullmatch(r"/orgs/(\w+)/members", path):
            return self.page(request, [self.user(n) for n in self.orgs[m[1]]])
        m = re.fullmatch(r"/repos/(acme/[\w-]+)(?:/(.*))?", path)
        repo = next((r for r in self.repos.values() if m and r["json"]["full_name"] == m[1]), None)
        if not repo:
            return httpx.Response(404, json={"message": "Not Found"})
        rest = m[2] or ""
        if not rest:
            return httpx.Response(200, json=repo["json"])
        if rest == "collaborators":
            assert q["affiliation"] == "all"
            return self.page(request, [shape("collaborator", **self.user(n)) for n in repo["readers"]])
        if rest == "teams":
            return self.page(request, repo["teams"])
        if rest == "issues":
            assert q["state"] == "all"
            return self.updated(request, repo["issues"])
        if m := re.fullmatch(r"issues/(\d+)", rest):
            row = repo["issues"].get(int(m[1]))
            return httpx.Response(200, json=row) if row else httpx.Response(404, json={})
        if rest == "issues/comments":
            return self.updated(request, repo["comments"])
        if rest == "pulls/comments":
            return self.updated(request, repo["review_comments"])
        if m := re.fullmatch(r"git/trees/(.+)", rest):
            return self.tree(repo, m[1], "recursive" in q)
        raise AssertionError(f"unexpected request {path}")

    def page(self, request: httpx.Request, rows: list) -> httpx.Response:
        size, number = int(request.url.params.get("per_page", 30)), int(request.url.params.get("page", 1))
        headers = {}
        if len(rows) > size * number:
            headers["Link"] = f'<{request.url.copy_set_param("page", number + 1)}>; rel="next"'
        return httpx.Response(200, json=rows[size * (number - 1):size * number], headers=headers)

    def updated(self, request: httpx.Request, rows: dict) -> httpx.Response:
        q = request.url.params
        assert (q["sort"], q["direction"]) == ("updated", "asc")
        found = sorted((r for r in rows.values() if r["updated_at"] >= q.get("since", "")),
                       key=lambda r: r["updated_at"])
        return self.page(request, found)

    def tree(self, repo: dict, ref: str, recursive: bool) -> httpx.Response:
        if ref == "main":
            if not repo["files"]:
                return httpx.Response(409, json={"message": "Git Repository is empty."})
            ref = sha(json.dumps(repo["files"], sort_keys=True))
            repo["trees"][ref] = dict(repo["files"])
        if ref not in repo["trees"]:
            return httpx.Response(404, json={"message": "Not Found"})
        files = repo["trees"][ref]
        cut = recursive and self.truncate and any("/" in p for p in files)
        entries = {}
        for path, text in files.items():
            folder, _, rest = path.partition("/")
            if recursive or not rest:
                entries[path] = {"path": path, "mode": "100644", "type": "blob", "size": len(text),
                                 "sha": sha(text), "url": ""}
            else:
                inside = {p.partition("/")[2]: t for p, t in files.items() if p.startswith(folder + "/")}
                sub = sha(json.dumps(inside, sort_keys=True))
                repo["trees"][sub] = inside
                entries[folder] = {"path": folder, "mode": "040000", "type": "tree", "sha": sub, "url": ""}
        rows = list(entries.values())[:1] if cut else list(entries.values())
        return httpx.Response(200, json=shape("tree", sha=ref, tree=rows, truncated=cut))

    def reviews(self, reviews: list, after: str | None = None) -> dict:
        start = int(after or 0)
        end = start + self.review_page
        return {"nodes": reviews[start:end],
                "pageInfo": {"hasNextPage": end < len(reviews), "endCursor": str(end)}}

    def graphql(self, body: dict) -> httpx.Response:
        name = re.match(r"query (\w+)", body["query"])[1]
        v = body["variables"]
        if name == "Emails":
            names = [i.removeprefix("U_") for i in v["ids"]]
            nodes = [{"databaseId": self.ids[n], "organizationVerifiedDomainEmails": self.emails.get(n, [])}
                     for n in names]
            return httpx.Response(200, json={"data": {"nodes": nodes}})
        if name == "Alive":
            return httpx.Response(200, json={"data": {"rateLimit": {"remaining": 4000}}})
        if name == "Counts":
            nodes = []
            for repo in (self.repos.get(int(i.removeprefix("R_"))) for i in v["ids"]):
                pulls = repo and sum("pull_request" in x for x in repo["issues"].values())
                nodes.append(repo and {
                    "databaseId": repo["json"]["id"], "pullRequests": {"totalCount": pulls},
                    "issues": {"totalCount": len(repo["issues"]) - pulls + self.uncounted_issues}})
            return httpx.Response(200, json={"data": {"nodes": nodes}})
        if name == "Details":
            return httpx.Response(200, json={"data": {"nodes": [self.details(i) for i in v["ids"]]}})
        if name == "Reviews":
            _, rid, number = v["id"].split("_")
            reviews = self.reviews(self.repos[int(rid)]["more"][int(number)]["reviews"], v["after"])
            return httpx.Response(200, json={"data": {"node": {"reviews": reviews}}})
        repo = next(r for r in self.repos.values() if r["json"]["full_name"] == f"{v['owner']}/{v['name']}")
        if name == "ReviewIds":
            nodes = [{"id": row["node_id"], "number": n, "reviews": self.reviews(repo["more"][n]["reviews"])}
                     for n, row in repo["issues"].items() if "pull_request" in row]
            start = int(v["after"] or 0)        # one pull request a page
            pulls = {"nodes": nodes[start:start + 1],
                     "pageInfo": {"hasNextPage": start + 1 < len(nodes), "endCursor": str(start + 1)}}
            return httpx.Response(200, json={"data": {"repository": {"pullRequests": pulls}}})
        assert name == "Files"
        blobs = {sha(t): t for tree in repo["trees"].values() for t in tree.values()}
        out: dict = {"ref": {"target": {}}}
        for i in range(sum(k.startswith("o") and k[1:].isdigit() for k in v)):
            text = blobs[v[f"o{i}"]]
            out[f"b{i}"] = {"text": None if text.startswith("\0") else text, "isTruncated": False}
            out["ref"]["target"][f"h{i}"] = {"nodes": [{
                "committedDate": "2026-01-05T10:00:00+05:30",
                "author": {"user": {"databaseId": self.ids["asha"], "login": "asha"}}}]}
        return httpx.Response(200, json={"data": {"repository": out}})

    def details(self, node_id: str) -> dict:
        _, rid, number = node_id.split("_")
        more = self.repos[int(rid)]["more"][int(number)]

        def ref(pair):
            return {"number": pair[1], "repository": {"databaseId": pair[0]}} if pair else None

        if "pull_request" in self.repos[int(rid)]["issues"][int(number)]:
            return {"__typename": "PullRequest", "id": node_id,
                    "closingIssuesReferences": {"nodes": [ref(p) for p in more["closes"]]},
                    "reviews": self.reviews(more["reviews"])}
        return {"__typename": "Issue", "id": node_id, "duplicateOf": ref(more["duplicate"]),
                "parent": ref(more["parent"]), "blockedBy": {"nodes": [ref(p) for p in more["blocked_by"]]}}


def sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


ASHA, BEN, OLU, CLEO, OUTSIDER = (f"github:user:{i}" for i in range(1, 6))
API_REPO, SITE = "github:repo:10", "github:repo:20"


@pytest.fixture(autouse=True)
def rounds_in_listed_order(monkeypatch):
    """Rounds check the repositories in random order. Tests need to know which comes first."""
    monkeypatch.setattr(github, "random", SimpleNamespace(sample=lambda ids, k: list(ids)), raising=False)


@pytest.fixture
def hub() -> GitHub:
    """acme/api is private to Asha and the contractor Cleo. acme/site is public."""
    h = GitHub()
    h.repo(10, "api", True, ["asha", "cleo"])
    h.repo(20, "site", False, ["asha"])
    h.issue(10, 1, "Payments fail", "Card retries break", assignees=[h.user("asha")],
            assignee=h.user("asha"))
    h.issue(10, 2, "Fix retries", "See the issue", pull=True)
    h.repos[10]["more"][2]["closes"] = [(10, 1)]
    h.comment(10, 1, "Happens with Visa only")
    h.comment(10, 2, "Name this better", review=True)
    h.review(10, 2, "Ship it")
    h.issue(20, 1, "Typo on the home page", by="outsider")
    h.repos[10]["files"] = {"README.md": "# API", "docs/adr/1.md": "Use queues", "src/main.py": "secret = 1",
                            ".github/CODEOWNERS": "* @asha\n/pay/ @acme/payments @gone\n"}
    h.repos[10]["teams"] = [{"id": 77, "slug": "payments", "name": "Payments"}]
    return h


def synced(hub: GitHub) -> tuple[MiniStore, GitHubConnector]:
    c = hub.connector()
    store = MiniStore()
    return store.run(c.sync(None, store.incarnation)), c


# Content

def test_backfill_reads_every_kind_of_content(hub):
    store, _ = synced(hub)
    kinds = {i.id.split(":")[1]: i.kind for i in store.items.values()}
    assert kinds == {"issue": kinds["issue"], "comment": "comment", "review_comment": "comment",
                     "review": "comment", "doc": "document"}
    issue, pull = store.items["github:issue:10/1"], store.items["github:issue:10/2"]
    assert (issue.kind, issue.title, issue.body, issue.author_id) == (
        "issue", "Payments fail", "Card retries break", ASHA)
    assert issue.properties["key"] == "acme/api#1" and issue.properties["assignee"] == ASHA
    assert issue.url == "https://github.com/acme/api/issues/1"
    assert pull.kind == "pull_request" and pull.properties["reviews"][0]["state"] == "approved"
    comments = [i for i in store.items.values() if i.kind == "comment"]
    assert {c.thread_id for c in comments} == {issue.id, pull.id}
    assert {i.properties["path"] for i in store.items.values() if i.kind == "document"} == {
        "README.md", "docs/adr/1.md", ".github/CODEOWNERS"}
    assert not any("secret = 1" in i.body for i in store.items.values())


def test_large_review_ids_survive_and_pending_reviews_do_not(hub):
    vid = hub.review(10, 2, "Please split this", "CHANGES_REQUESTED")
    hub.review(10, 2, "my unfinished draft", "PENDING")
    store, _ = synced(hub)
    assert vid > 2**32 and store.items[f"github:review:{vid}"].status == "changes_requested"
    assert "unfinished" not in store.visible_text(ASHA)


def test_only_relations_github_records_become_links(hub):
    hub.issue(10, 3, "Card retries, again", "duplicate of nothing, closes #1, blocks #2")
    hub.repos[10]["more"][3] |= {"blocked_by": [(10, 1)], "parent": (10, 1), "duplicate": (20, 1)}
    store, _ = synced(hub)
    one, two, three = (f"github:issue:10/{n}" for n in (1, 2, 3))
    links = {(x.src, x.rel, x.dst) for x in store.links}
    owner = "github:doc:10/.github/CODEOWNERS"
    assert links == {(one, "assigned_to", ASHA), (two, "closes", one), (one, "blocks", three),
                     (three, "part_of", one), (three, "duplicates", "github:issue:20/1"),
                     (owner, "code_owned_by", ASHA), (owner, "code_owned_by", "github:team:77")}
    assert all(x.basis == "recorded" and x.origin == "source" for x in store.links)


def test_a_link_into_a_private_repository_is_not_visible_from_the_public_one(hub):
    hub.issue(20, 2, "Follow-up", pull=True)
    hub.repos[20]["more"][2]["closes"] = [(10, 1)]
    store, _ = synced(hub)
    link = ("github:issue:20/2", "closes", "github:issue:10/1")
    assert link in store.visible_links(ASHA) and link not in store.visible_links(BEN)
    assert "10/1" not in store.visible_text(BEN)


def test_code_owners_are_their_own_fact(hub):
    store, _ = synced(hub)
    item = store.items["github:doc:10/.github/CODEOWNERS"]
    assert item.properties["rules"] == [{"path": "*", "owners": ["@asha"]},
                                        {"path": "/pay/", "owners": ["@acme/payments", "@gone"]}]
    assert item.properties["code_owners"] == [ASHA, "github:team:77"]
    assert not {"assignee", "lead"} & set(item.properties)


def test_an_owner_replaced_by_a_later_rule_is_not_an_owner():
    def owners(text):
        return [o for r in effective_rules(parse_codeowners(text)) for o in r["owners"]]

    assert owners("/a @old\n/b @bo\n/a @new\n") == ["@bo", "@new"]
    assert owners("/a @old\n* @all\n/b @bo\n") == ["@all", "@bo"]


def test_only_a_live_pull_request_closes_an_issue(hub):
    hub.repos[10]["issues"][2]["state"] = "closed"
    store, _ = synced(hub)
    assert not any(x.rel == "closes" for x in store.links)
    hub.repos[10]["issues"][2]["pull_request"]["merged_at"] = hub.stamp()
    store, _ = synced(hub)
    assert any(x.rel == "closes" for x in store.links)


def test_a_documents_last_editor_is_not_called_its_author(hub):
    store, _ = synced(hub)
    readme = store.items["github:doc:10/README.md"]
    assert readme.author_id is None and readme.properties["last_changed_by"] == ASHA


def test_many_reviews_and_large_trees_are_read_in_parts(hub):
    ids = {f"github:review:{hub.review(10, 2, f'round {n}')}" for n in range(5)}
    whole, _ = synced(hub)
    hub.review_page, hub.truncate = 2, True
    store, c = synced(hub)
    assert store.items == whole.items and ids <= set(store.items)
    hub.tick()
    store.run(c.access())
    assert store.items == whole.items


def test_codeowners_and_document_rules():
    assert parse_codeowners("# note\n\n*.js  @a  b@c.test # why\n/x\\ y/ @b\n/none\n") == [
        {"path": "*.js", "owners": ["@a", "b@c.test"]}, {"path": "/x y/", "owners": ["@b"]},
        {"path": "/none", "owners": []}]
    for path in ("src/a.md", "README", "readme.rst", "pkg/README.md", "dist/readme.md",
                 "docs/build/a.md", "docs/a/b.md", "web/doc/x.txt"):
        assert is_document(path), path
    for path in ("docs/logo.png", "dist/notes.md", "node_modules/x/README.md", "docs/x.py", "readme.exe"):
        assert not is_document(path), path


def commits_without_files(hub, tree="4b825dc642cb6eb9a060e54bf8d69288fbee4904"):
    """What GitHub answers for a repository whose commits left no file: no tree, but a branch."""
    def missing(request):
        return httpx.Response(404, json={"message": "Not Found"})

    def branch(request):
        if tree is None:
            return missing(request)
        return httpx.Response(200, json={"name": "main", "commit": {"commit": {"tree": {"sha": tree}}}})

    hub.replies += [("api/git/trees/", missing), ("api/branches/main$", branch)]
    hub.repos[10]["files"] = {}


def documents(store, repo=API_REPO):
    return {i.properties["path"] for i in store.items.values()
            if i.kind == "document" and i.container_id == repo}


def test_a_repository_with_commits_but_no_files_syncs_and_drops_its_documents(hub):
    store, c = synced(hub)
    assert documents(store)
    hub.tick()
    commits_without_files(hub)
    store.run(c.sync(store.cursor, store.incarnation))
    assert not documents(store) and documents(synced(hub)[0]) == set()
    hub.tick(600)
    store.run(c.sync(store.cursor, store.incarnation))
    hub.log.clear()
    store.run(c.sync(store.cursor, store.incarnation))
    assert not any("trees" in p for p in hub.log)


@pytest.mark.parametrize("tree", ["0" * 40, None])      # a branch with files, and no branch at all
def test_a_missing_tree_is_otherwise_a_failure_that_keeps_no_unconfirmed_documents(hub, tree):
    store, c = synced(hub)
    hub.tick()
    commits_without_files(hub, tree)
    with pytest.raises(Unfinished, match="404"):
        store.run(c.sync(store.cursor, store.incarnation))
    assert not documents(store) and "tree" not in json.loads(store.cursor)["repos"]["10"]
    hub.replies.clear()
    hub.repos[10]["files"] = {"README.md": "# API"}
    store.run(c.sync(store.cursor, store.incarnation))
    assert documents(store) == {"README.md"}


def test_a_limit_while_the_branch_is_read_deletes_no_documents(hub):
    store, c = synced(hub)
    before = documents(store)
    hub.tick()
    commits_without_files(hub)
    hub.replies.insert(0, ("api/branches/main$", lambda request: httpx.Response(
        429, headers={"retry-after": "30"}, json={})))
    with pytest.raises(Unfinished, match=r"documents of github:repo:10 \(rate limited\)"):
        store.run(c.sync(store.cursor, store.incarnation))
    assert documents(store) == before


@pytest.mark.parametrize("base", ["https://ghe.acme.test/api/v3", "https://ghe.acme.test/api/v3/"])
def test_enterprise_server_has_graphql_beside_its_rest_api(hub, base):
    asked = []

    def enterprise(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        asked.append(path)
        if path != "/api/graphql" and not path.startswith("/api/v3/"):
            return httpx.Response(404, json={})
        plain = "/graphql" if path == "/api/graphql" else path.removeprefix("/api/v3")
        return hub.handle(httpx.Request(request.method, request.url.copy_with(path=plain),
                                        headers=request.headers, content=request.content))

    c = GitHubConnector(hub.token, httpx.Client(transport=httpx.MockTransport(enterprise)),
                        base_url=base, now=lambda: hub.time, sleep=hub.sleep)
    store = MiniStore()
    store.run(c.sync(None, store.incarnation))
    assert "/api/graphql" in asked and "/api/v3/graphql" not in asked
    assert "README.md" in documents(store)


@pytest.mark.parametrize("truncate", [False, True])
def test_documents_are_found_anywhere_but_not_in_other_peoples_or_generated_folders(hub, truncate):
    kept = {"CONTRIBUTING.md", "src/pay/notes.mdx", "src/pay/design.adoc", "a/b/c/runbook.txt", "x.rst"}
    left_out = {f"{folder}/a.md" for folder in ("node_modules", "vendor", "third_party", "dist", "build",
                                                "web/Build", "target", "site-packages", ".venv")}
    hub.repos[10]["files"] = {p: p for p in kept | left_out | {"src/main.py", "requirements.txt",
                                                              "api/requirements-dev.txt", "CMakeLists.txt"}}
    hub.truncate = truncate
    assert documents(synced(hub)[0]) == kept


@pytest.mark.parametrize("truncate", [False, True])
def test_no_folder_rule_drops_what_was_indexed_before(hub, truncate):
    paths = ("docs/build/deploy.md", "docs/target/x.md", "docs/dist/a.md", "docs/venv/setup.txt",
             "build/README.md", "target/docs/y.rst", "dist/readme", "site-packages/pkg/README.md")
    kept = {folder + path for folder in ("", "packages/") for path in paths}
    hub.repos[10]["files"] = {p: p for p in kept}
    hub.truncate = truncate
    assert documents(synced(hub)[0]) == kept


def test_documents_an_older_version_passed_over_are_read_on_the_next_sync(hub, monkeypatch):
    hub.repos[10]["files"] = {"README.md": "# API", "src/notes.md": "Retry twice"}
    with monkeypatch.context() as older:
        older.setattr(github, "is_document", lambda path: path == "README.md")
        store, c = synced(hub)
    assert documents(store) == {"README.md"}
    cursor = json.loads(store.cursor)
    for progress in cursor["repos"].values():
        progress.pop("rules", None)
    store.run(c.sync(json.dumps(cursor), store.incarnation))
    assert documents(store) == {"README.md", "src/notes.md"}


def test_comments_nobody_sees_at_github_are_not_stored(hub):
    hidden = "<!-- HIDDEN acme/site#1 -->"
    hub.issue(10, 5, f"Title {hidden}", f"Body {hidden}\n```\n<!-- shown in code -->\n```\n<!-- HIDDEN too")
    hub.comment(10, 5, f"Said {hidden}")
    hub.comment(10, 2, f"Reviewed {hidden}", review=True)
    hub.review(10, 2, f"Approved {hidden}")
    hub.repos[10]["files"] = {"README.md": f"Docs {hidden}", "docs/a.txt": "Plain <!-- shown as text -->"}
    store, _ = synced(hub)
    text = store.visible_text(ASHA)
    assert "HIDDEN" not in text and all(w in text for w in ("Title", "Body", "Said", "Reviewed", "Approved"))
    assert "<!-- shown in code -->" in text and "<!-- shown as text -->" in text
    assert not store.real.links(store.scope(ASHA), "github:issue:10/5")


# Access

def test_private_repositories_follow_the_collaborator_list(hub):
    store, _ = synced(hub)
    assert store.containers[API_REPO].acl.mode == "restricted"
    assert store.can_open(ASHA, API_REPO) and store.can_open(CLEO, API_REPO)
    assert not store.can_open(BEN, API_REPO) and not store.can_open(OLU, API_REPO)


def test_public_repositories_are_for_members_and_collaborators_not_every_known_account(hub):
    store, _ = synced(hub)
    assert store.can_open(BEN, SITE)
    assert OUTSIDER in store.principals and not store.can_open(OUTSIDER, SITE)
    assert not store.can_open(CLEO, SITE)


def test_an_internal_repository_is_not_treated_as_public(hub):
    hub.repos[20]["json"] |= {"private": True, "visibility": "internal"}
    store, _ = synced(hub)
    assert store.containers[SITE].acl.mode == "restricted" and not store.can_open(BEN, SITE)


def test_only_emails_the_organisation_verified_identify_a_person(hub):
    store, _ = synced(hub)
    assert (store.principals[ASHA].email, store.principals[ASHA].email_verified) == ("asha@acme.test", True)
    assert (store.principals[OLU].email, store.principals[OLU].email_verified) == (None, False)


def test_a_partial_reader_list_gives_nobody_access(hub):
    hub.ids |= {f"u{i}": 1000 + i for i in range(150)}
    hub.repos[10]["readers"] = ["asha", *(f"u{i}" for i in range(150))]

    def second_page_fails(request):
        return httpx.Response(403, json={}) if request.url.params.get("page") == "2" else None

    hub.replies.append(("api/collaborators", second_page_fails))
    store, c = synced(hub)
    assert store.containers[API_REPO].acl.complete is False
    assert not store.can_open(ASHA, API_REPO) and store.visible(ASHA) == store.visible(BEN)
    with pytest.raises(Unfinished, match="readers of github:repo:10"):
        store.run(c.access(sweep=False))
    assert not store.can_open(ASHA, API_REPO)
    hub.replies.clear()
    store.run(c.access(sweep=False))
    assert store.can_open(ASHA, API_REPO) and store.can_open("github:user:1149", API_REPO)


def limited(request):
    return httpx.Response(429, headers={"retry-after": "30"}, json={})


def test_a_limit_while_the_old_tree_is_read_is_not_taken_for_a_missing_tree(hub):
    store, c = synced(hub)
    old = json.loads(store.cursor)["repos"]["10"]["tree"]
    hub.tick(600)
    hub.repos[10]["files"]["docs/new.md"] = "x"
    hub.replies.append((f"git/trees/{old}", lambda request: httpx.Response(
        403, json={"message": "You have exceeded a secondary rate limit."})))
    hub.log.clear()
    with pytest.raises(Unfinished, match=r"documents of github:repo:10 \(rate limited\)"):
        store.run(c.sync(store.cursor, store.incarnation))
    assert json.loads(store.cursor)["repos"]["10"]["tree"] == old


def test_one_limited_reader_list_does_not_hold_up_the_next_repository(hub):
    hub.repos[20]["json"] |= {"private": True, "visibility": "private"}
    hub.repos[20]["readers"] = ["asha", "cleo"]
    store, c = synced(hub)
    hub.repos[20]["readers"] = ["asha"]
    hub.replies.append(("api/collaborators", limited))
    with pytest.raises(Unfinished, match=r"readers of github:repo:10 \(rate limited\)"):
        store.run(c.access(sweep=False))
    assert not store.can_open(CLEO, SITE) and store.can_open(ASHA, SITE)
    assert not store.can_open(ASHA, API_REPO)       # its own readers can not be confirmed


def reader_lists_asked(hub):
    """The repositories whose reader list was asked for, in the order first asked."""
    return list(dict.fromkeys(p.split("/")[3] for p in hub.log if p.endswith("/collaborators")))


def test_three_limited_reader_lists_in_a_row_end_the_round(hub):
    names = [f"r{n}" for n in range(1, 7)]
    for n, name in enumerate(names, 1):
        hub.repo(100 + n, name, True, ["asha", "cleo"])
    store, c = synced(hub)
    for n in range(1, 7):
        hub.repos[100 + n]["readers"] = ["asha"]
    hub.replies.append((r"/(api|site|r1)/collaborators", limited))      # the first three repositories
    hub.log.clear()
    with pytest.raises(Unfinished, match=r"5 repositories not checked.*rate limited"):
        store.run(c.access(sweep=False))
    assert reader_lists_asked(hub) == ["api", "site", "r1"]
    assert store.can_open(CLEO, "github:repo:102")      # left as it was, not recorded as checked
    hub.replies.pop()
    store.run(c.access(sweep=False))
    assert not any(store.can_open(CLEO, f"github:repo:{100 + n}") for n in range(1, 7))


@pytest.mark.parametrize("restarts", [True, False])
def test_lists_that_stay_limited_do_not_keep_other_repositories_out_for_good(hub, monkeypatch, restarts):
    monkeypatch.setattr(github, "random", random.Random(1))
    for n in range(1, 7):
        hub.repo(100 + n, f"r{n}", True, ["asha", "cleo"])
    store, c = synced(hub)
    for n in range(1, 7):
        hub.repos[100 + n]["readers"] = ["asha"]
    hub.replies.append((r"/(api|site|r1)/collaborators", limited))
    for _ in range(12):
        c = hub.connector() if restarts else c      # a restart forgets everything the connector remembers
        with pytest.raises(Unfinished):
            store.run(c.access(sweep=False))
    assert not any(store.can_open(CLEO, f"github:repo:{100 + n}") for n in range(2, 7))


def test_a_skipped_repository_that_disappears_during_the_round_is_still_removed(hub):
    for n in range(1, 4):
        hub.repo(100 + n, f"r{n}", True, ["asha"])
    store, c = synced(hub)

    def gone_meanwhile(request):
        hub.repos.pop(103, None)
        return limited(request)

    hub.replies.append(("/collaborators", gone_meanwhile))
    with pytest.raises(Unfinished):
        store.run(c.access(sweep=False))
    assert "github:repo:103" not in store.containers


def test_a_source_that_refuses_everything_is_not_asked_about_every_repository(hub):
    for n in range(1, 9):
        hub.repo(100 + n, f"r{n}", True, ["asha"])
    store, c = synced(hub)
    hub.replies.append(("/collaborators", limited))
    hub.log.clear()
    with pytest.raises(Unfinished, match="not checked"):
        store.run(c.access(sweep=False))
    assert len(reader_lists_asked(hub)) == 3


def test_unreadable_readers_hide_a_public_repository_too(hub):
    hub.replies.append(("site/collaborators", lambda r: httpx.Response(403, json={})))
    store, _ = synced(hub)
    assert not store.can_open(BEN, SITE)


def test_an_unreadable_member_list_makes_nobody_a_member(hub):
    store, c = synced(hub)
    assert store.can_open(BEN, SITE)
    hub.replies.append(("orgs/acme/members", lambda r: httpx.Response(403, json={})))
    with pytest.raises(Unfinished, match="members of github:org:"):
        store.run(c.access(sweep=False))
    assert not store.can_open(BEN, SITE) and store.can_open(ASHA, SITE)


def test_somebody_who_leaves_the_organisation_loses_public_repositories(hub):
    store, c = synced(hub)
    hub.orgs["acme"].remove("ben")
    store.run(c.access(sweep=False))
    assert not store.can_open(BEN, SITE) and store.can_open(OLU, SITE)


def test_a_collaborator_without_stated_permissions_gets_nothing(hub):
    def no_permissions(request):
        return httpx.Response(200, json=[shape("collaborator", **hub.user("asha")) | {"permissions": None}])

    hub.replies.append(("api/collaborators", no_permissions))
    store, _ = synced(hub)
    assert not store.can_open(ASHA, API_REPO)


def test_removed_collaborator_loses_access_on_the_next_check(hub):
    store, c = synced(hub)
    hub.repos[10]["readers"] = ["asha"]
    store.run(c.access(sweep=False))
    assert not store.can_open(CLEO, API_REPO) and store.can_open(ASHA, API_REPO)


def test_a_repository_going_private_is_restricted_before_any_new_content(hub):
    store, c = synced(hub)
    assert store.can_open(BEN, SITE)
    hub.repos[20]["json"] |= {"private": True, "visibility": "private"}
    hub.issue(20, 9, "Now secret")
    for batch in c.sync(store.cursor, store.incarnation):
        store.apply(batch)
        assert "Now secret" not in store.visible_text(BEN)
    assert not store.can_open(BEN, SITE) and "Now secret" in store.visible_text(ASHA)


@pytest.mark.parametrize("wait", [1, 400, 1800])
def test_text_written_after_going_private_never_reaches_the_old_readers(hub, wait):
    def private_then_answer(request):
        if len(hits) == 0:
            hits.append(1)
            hub.time += wait
            hub.repos[20]["json"] |= {"private": True, "visibility": "private"}
            hub.issue(20, 7, "Merger plan")

    hits: list = []
    hub.replies.append(("site/issues$", private_then_answer))
    store = MiniStore()
    for batch in hub.connector().sync(None, store.incarnation):
        store.apply(batch)
        assert "Merger plan" not in store.visible_text(BEN)
    assert "Merger plan" in store.visible_text(ASHA)


def test_a_name_that_changes_hands_does_not_bring_its_readers_along(hub):
    def swap(request):
        if hub.repos[10]["json"]["full_name"] == "acme/api":
            hub.repos[10]["json"] |= {"full_name": "acme/api-old", "name": "api-old"}
            hub.repo(40, "api", True, ["olu"])

    store, c = synced(hub)
    assert not store.can_open(OLU, API_REPO)
    hub.replies.append(("api/collaborators", swap))
    store.run(c.access(sweep=False))
    assert not store.can_open(OLU, API_REPO) and store.can_open(ASHA, API_REPO)


def test_a_slow_check_does_not_reopen_what_a_later_one_closed(hub):
    store, c = synced(hub)
    slow = c.access(sweep=False)
    store.apply(next(slow))                     # has read that acme/site is public
    hub.tick()
    hub.repos[20]["json"] |= {"private": True, "visibility": "private"}
    store.run(c.access(sweep=False))
    hub.tick()
    real_time = {x.acl.observed_at for b in slow for x in b.containers if x.id == SITE
                 and x.acl.mode == "members"}
    closed_at = store.containers[SITE].acl.observed_at
    assert all(at < closed_at for at in real_time) and not store.can_open(BEN, SITE)


@pytest.mark.parametrize("where", ["site/collaborators", "site/issues$"])
def test_a_reused_name_does_not_mix_two_repositories(hub, where):
    def swap(request):
        if hub.repos[20]["json"]["full_name"] == "acme/site":
            hub.repos[20]["json"] |= {"full_name": "acme/site-old", "name": "site-old"}
            hub.repo(30, "site", True, ["olu"])
            hub.issue(30, 5, "Salaries")

    hub.replies.append((where, swap))
    store, c = synced(hub)
    assert "Salaries" not in store.visible_text(BEN)
    assert not any(i.container_id == SITE and i.title == "Salaries" for i in store.items.values())
    store.run(c.sync(store.cursor, store.incarnation))
    assert "Salaries" in store.visible_text(OLU) and "Salaries" not in store.visible_text(BEN)
    assert "Typo" in store.visible_text(BEN)


def test_access_sends_readers_first_and_no_content(hub):
    batches = list(hub.connector().access())
    assert not any(b.items or b.links or b.changes for b in batches)
    first_scan = next(i for i, b in enumerate(batches) if b.scans)
    assert all(b.scans for b in batches[first_scan:])
    assert {p.id for b in batches for p in b.principals} >= {ASHA, BEN, OLU, CLEO}
    assert not any(b.scans for b in hub.connector().access(sweep=False))
    assert all(c.acl.observed_at == datetime.fromtimestamp(hub.time, UTC)
               for b in batches for c in b.containers)


# Revocation and deletion

def test_a_repository_the_token_loses_is_deleted_and_read_again_if_it_returns(hub):
    store, c = synced(hub)
    lost = hub.repos.pop(10)
    store.run(c.sync(store.cursor, store.incarnation))
    assert API_REPO not in store.containers
    assert API_REPO not in {i.container_id for i in store.items.values()}
    hub.repos[10] = lost
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:issue:10/1" in store.items and "github:doc:10/README.md" in store.items


def test_a_repository_that_left_and_returned_between_syncs_of_two_processes_is_read_again(hub):
    store, _ = synced(hub)
    before = set(store.items)
    hub.time += 7200
    lost = hub.repos.pop(10)
    store.run(hub.connector().access())
    assert API_REPO not in store.containers
    hub.repos[10] = lost
    store.run(hub.connector().access())         # stored again, still empty
    store.run(hub.connector().sync(store.cursor, store.incarnation))
    assert set(store.items) == before


@pytest.mark.parametrize("waits, runs", [("sync", "sweep"), ("sync", "light"), ("sweep", "light")])
def test_access_finishes_while_something_else_waits_for_its_rate_limit(hub, waits, runs):
    store, c = synced(hub)
    waiting, resume = threading.Event(), threading.Event()
    main = threading.current_thread()

    def sleep(seconds):
        assert threading.current_thread() is not main, "access() was held up"
        waiting.set()
        assert resume.wait(20)
        hub.time += seconds

    hub.sleep = sleep
    c = hub.connector()
    hub.replies.append(("api/issues$", httpx.Response(429, headers={"Retry-After": "1800"})))
    batches: list = []
    slow = c.sync(store.cursor, store.incarnation) if waits == "sync" else c.access()
    thread = threading.Thread(target=lambda: batches.extend(slow))
    thread.start()
    try:
        assert waiting.wait(20)
        hub.repos[10]["readers"] = ["asha"]
        store.run(c.access(sweep=runs == "sweep"))
        assert not store.can_open(CLEO, API_REPO)
    finally:
        resume.set()
        thread.join(20)
    assert not thread.is_alive() and batches


def test_a_repository_that_disappears_during_the_sync(hub):
    hub.replies.append(("api/issues$", lambda r: hub.repos.pop(10, None) and None))
    store, _ = synced(hub)
    assert API_REPO not in store.containers and "github:issue:20/1" in store.items


def test_a_revoked_token_raises_and_deletes_nothing(hub):
    store, c = synced(hub)
    before = set(store.items)
    hub.token = "new"
    with pytest.raises(HttpError) as e:
        store.run(c.access())
    assert e.value.status == 401 and set(store.items) == before


def test_a_deleted_issue_takes_its_comments_with_it(hub):
    store, c = synced(hub)
    assert "Visa" in store.visible_text(ASHA)
    del hub.repos[10]["issues"][1]
    hub.repos[10]["comments"].clear()
    hub.tick()
    store.run(c.access(sweep=True))
    assert "github:issue:10/1" not in store.items and "Visa" not in store.visible_text(ASHA)
    assert "github:issue:10/2" in store.items and any(i.startswith("github:review:") for i in store.items)


def test_a_sweep_after_a_sync_removes_nothing_that_still_exists(hub):
    store, c = synced(hub)
    before = set(store.items)
    hub.tick()
    store.run(c.access())
    assert set(store.items) == before


def test_an_incomplete_list_deletes_nothing_of_its_own_and_does_not_block_the_others(hub):
    store, c = synced(hub)
    comments = {i for i in store.items if i.startswith("github:comment:")}
    hub.repos[10]["comments"].clear()
    hub.repos[10]["review_comments"].clear()
    hub.replies.append(("api/issues/comments", lambda r: httpx.Response(500)))
    hub.tick()
    with pytest.raises(Unfinished):
        store.run(c.access())
    assert comments and comments <= set(store.items)
    assert not any(i.startswith("github:review_comment:") for i in store.items)


def test_a_list_that_is_switched_off_is_dropped_and_read_again_when_it_returns(hub):
    store, c = synced(hub)
    before = set(store.items)
    hub.time += 7200
    hub.replies.append(("api/issues/comments", lambda r: httpx.Response(410, json={})))
    store.run(c.sync(store.cursor, store.incarnation))
    assert "Visa" not in store.visible_text(ASHA) and "github:issue:10/1" in store.items
    hub.replies.clear()
    store.run(c.sync(store.cursor, store.incarnation))
    assert set(store.items) == before


def test_a_document_deleted_and_restored_comes_back(hub):
    store, c = synced(hub)
    files = hub.repos[10]["files"]
    text = files.pop("README.md")
    hub.tick()
    store.run(c.access())
    files["README.md"] = text
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:doc:10/README.md" in store.items
    del files["README.md"]
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:doc:10/README.md" not in store.items
    files["README.md"] = text
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:doc:10/README.md" in store.items


def test_a_document_deleted_while_documents_are_read_is_gone_at_the_end(hub):
    hub.repos[10]["files"] = {f"docs/{n:02}.md": f"page {n}" for n in range(35)}

    def delete_one(request):
        if json.loads(request.content)["query"].startswith("query Files"):
            hub.repos[10]["files"].pop("docs/30.md", None)
            hub.tick()

    hub.replies.append(("graphql", delete_one))
    store, _ = synced(hub)
    assert "github:doc:10/docs/29.md" in store.items and "github:doc:10/docs/30.md" not in store.items


# Incremental sync

def test_the_next_sync_reads_only_what_changed(hub):
    store, c = synced(hub)
    hub.time += 7200
    hub.repos[10]["issues"][1] |= {"title": "Payments fail for Visa", "state": "closed",
                                   "updated_at": hub.stamp()}
    hub.repos[10]["files"] = {"README.md": "# API v2"}
    batches = list(c.sync(store.cursor, store.incarnation))
    store.run(batches)
    assert store.items["github:issue:10/1"].title == "Payments fail for Visa"
    assert store.items["github:issue:10/1"].status == "closed"
    assert {i.properties["path"]: i.body for i in store.items.values() if i.kind == "document"} == {
        "README.md": "# API v2"}
    sent = {i.id for b in batches for i in b.items}
    assert "github:issue:10/1" in sent and "github:issue:20/1" not in sent  # reread, but nothing in it moved
    assert not any(i.startswith("github:doc:") and "README" not in i for i in sent)


def test_the_window_overlaps_so_a_late_arrival_is_not_missed(hub):
    store, c = synced(hub)
    late = datetime.fromtimestamp(hub.time - 300, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    hub.issue(20, 5, "Arrived late")
    hub.repos[20]["issues"][5]["updated_at"] = late
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:issue:20/5" in store.items


def test_an_unassigned_issue_loses_its_link(hub):
    store, c = synced(hub)
    hub.repos[10]["issues"][1] |= {"assignee": None, "assignees": [], "updated_at": hub.tick()}
    store.run(c.sync(store.cursor, store.incarnation))
    assert not any(x.rel == "assigned_to" for x in store.links)


def test_a_renamed_repository_keeps_its_id_and_refreshes_its_keys(hub):
    store, c = synced(hub)
    hub.repos[10]["json"] |= {"full_name": "acme/core", "name": "core",
                              "html_url": "https://github.com/acme/core"}
    store.run(c.sync(store.cursor, store.incarnation))
    assert store.containers[API_REPO].name == "acme/core"
    assert store.items["github:issue:10/1"].properties["key"] == "acme/core#1"


def test_many_issues_with_the_same_time_are_all_read(hub):
    for n in range(100, 350):
        hub.issue(20, n, f"Imported {n}")
        hub.repos[20]["issues"][n]["updated_at"] = "2026-02-01T00:00:00Z"
    store, _ = synced(hub)
    assert sum(i.title.startswith("Imported") for i in store.items.values()) == 250


def test_an_update_between_pages_of_the_same_second_hides_no_neighbour(hub):
    for n in range(100, 350):
        hub.issue(20, n, f"Imported {n}")
        hub.repos[20]["issues"][n]["updated_at"] = "2026-02-01T00:00:00Z"

    def update_an_early_one(request):
        if request.url.params.get("page") == "2" and not seen:
            seen.append(1)
            hub.repos[20]["issues"][100]["updated_at"] = hub.tick()

    seen: list = []
    hub.replies.append(("site/issues$", update_an_early_one))
    store, _ = synced(hub)
    assert seen and sum(i.title.startswith("Imported") for i in store.items.values()) == 250


def test_a_short_page_is_not_taken_for_the_last_one(hub):
    for n in range(100, 350):
        hub.issue(20, n, f"Bulk {n}")

    def one_row_short(request):
        if not seen:
            seen.append(1)
            reply = hub.updated(request, hub.repos[20]["issues"])
            return httpx.Response(200, json=reply.json()[:-1], headers={"Link": reply.headers["Link"]})

    seen: list = []
    hub.replies.append(("site/issues$", one_row_short))
    store, _ = synced(hub)
    assert sum(i.title.startswith("Bulk") for i in store.items.values()) == 250


def test_an_issue_updated_while_pages_are_read_hides_no_neighbour(hub):
    for n in range(100, 350):
        hub.issue(20, n, f"Bulk {n}")
    seen = []

    def update_an_early_one(request):
        seen.append(request)
        if len(seen) == 2:
            hub.repos[20]["issues"][100]["updated_at"] = hub.tick()

    hub.replies.append(("site/issues$", update_an_early_one))
    store, _ = synced(hub)
    assert sum(i.title.startswith("Bulk") for i in store.items.values()) == 250


# Failure

def test_rate_limits_are_waited_out(hub):
    hub.replies.append(("api/issues$", httpx.Response(
        403, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(hub.time) + 900)})))
    hub.replies.append(("graphql", httpx.Response(200, json={"errors": [{"type": "RATE_LIMITED"}]})))
    start = hub.time
    store, _ = synced(hub)
    assert "github:issue:10/1" in store.items and hub.time - start >= 900


@pytest.mark.parametrize("where, nth", [
    ("api/issues$", 2), ("api/issues/comments", 1), ("api/pulls/comments", 1), ("graphql", 1), ("graphql", 4),
    ("graphql", 8), ("git/trees", 1), ("site/collaborators", 1), ("site/issues$", 1)])
def test_a_crash_at_any_point_resumes_to_the_same_result(hub, where, nth):
    for n in range(100, 330):
        hub.issue(10, n, f"Bulk {n}")
    hub.repos[10]["files"] |= {f"docs/{n:02}.md": f"page {n}" for n in range(35)}
    whole, _ = synced(hub)
    hits = []

    def crash_once(request):
        hits.append(1)
        return Crash() if len(hits) == nth else None

    hub.replies.append((where, crash_once))
    store = MiniStore()
    with pytest.raises(Crash):
        store.run(hub.connector().sync(None, store.incarnation))
    store.run(hub.connector().sync(store.cursor, store.incarnation))
    assert store.items == whole.items and store.links == whole.links
    assert store.containers.keys() == whole.containers.keys()


def test_a_resumed_backfill_does_not_start_over(hub):
    for n in range(100, 330):
        hub.issue(10, n, f"Bulk {n}")
    hub.replies.append(("api/issues/comments", Crash()))
    store = MiniStore()
    with pytest.raises(Crash):
        store.run(hub.connector().sync(None, store.incarnation))
    hub.log.clear()
    store.run(hub.connector().sync(store.cursor, store.incarnation))
    assert hub.log.count("/repos/acme/api/issues") == 1


def test_a_failed_page_is_read_again_later_not_skipped(hub):
    hub.time += 7200
    hub.issue(10, 8, "Two hours after the first issue")
    def broken_details(request):
        if json.loads(request.content)["query"].startswith("query Details"):
            return httpx.Response(200, json={"data": None, "errors": [{"type": "INTERNAL"}]})

    for n in range(100, 120):
        hub.issue(10, n, f"Bulk {n}")
    hub.replies.append(("graphql", broken_details))
    store, c = MiniStore(), hub.connector()
    with pytest.raises(Unfinished, match="issues of github:repo:10"):
        store.run(c.sync(None, store.incarnation))
    assert "github:issue:10/1" not in store.items and "github:doc:10/README.md" in store.items
    hub.replies.clear()
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:issue:10/1" in store.items


def test_missing_details_are_asked_for_again(hub):
    def details_missing(request):
        if json.loads(request.content)["query"].startswith("query Details"):
            return httpx.Response(200, json={"data": {"nodes": [None, None]},
                                             "errors": [{"type": "NOT_FOUND", "path": ["nodes", 0]}]})

    hub.time += 7200
    hub.issue(10, 9, "Much newer, so the overlap does not reach the pull request")
    hub.replies.append(("graphql", details_missing))
    store, c = MiniStore(), hub.connector()
    with pytest.raises(Unfinished, match="issues/2 of github:repo:10"):
        store.run(c.sync(None, store.incarnation))
    assert "github:issue:10/2" in store.items and not any(x.rel == "closes" for x in store.links)
    hub.replies.clear()
    hub.time += 7200
    store.run(c.sync(store.cursor, store.incarnation))
    assert any(x.rel == "closes" for x in store.links)
    assert any(i.startswith("github:review:") for i in store.items)


@pytest.mark.parametrize("status", [403, 500])
def test_one_broken_repository_does_not_stop_the_others(hub, status):
    hub.replies.append((r"acme/api(/issues)?$", lambda r: httpx.Response(status, json={})))
    store = MiniStore()
    with pytest.raises(Unfinished, match=rf"github:repo:10.* \({status}\)"):  # the caller learns of it
        store.run(hub.connector().sync(None, store.incarnation))
    assert "github:issue:20/1" in store.items and "github:issue:10/1" not in store.items


def test_a_document_run_resumes_on_the_same_tree_and_then_catches_up(hub):
    hub.repos[10]["files"] = {f"docs/{n:02}.md": f"page {n}" for n in range(35)}
    calls = []

    def crash_in_files(request):
        if json.loads(request.content)["query"].startswith("query Files"):
            calls.append(1)
            if len(calls) == 3:
                return Crash()

    hub.replies.append(("graphql", crash_in_files))
    store = MiniStore()
    with pytest.raises(Crash):
        store.run(hub.connector().sync(None, store.incarnation))
    hub.replies.clear()
    del hub.repos[10]["files"]["docs/01.md"]        # already stored, and gone from the new tree
    c = hub.connector()
    store.run(c.sync(store.cursor, store.incarnation)).run(c.sync(store.cursor, store.incarnation))
    assert {i.properties["path"] for i in store.items.values() if i.kind == "document"} == set(
        hub.repos[10]["files"])


def test_an_app_token_lists_its_installation_and_include_narrows_it(hub):
    hub.token = "ghs_abc"
    store = MiniStore()
    store.run(hub.connector(include=["acme/site"]).sync(None, store.incarnation))
    assert set(store.containers) == {SITE} and "/installation/repositories" in hub.log
    assert "/repos/acme/api/issues" not in hub.log


@pytest.mark.parametrize("answer", [
    httpx.Response(200, json={"data": None, "errors": [{"message": "Something went wrong"}]}),
    httpx.Response(502)])
def test_one_issue_whose_details_fail_is_stored_without_them_and_tried_again(hub, answer):
    for n in range(100, 350):
        hub.issue(10, n, f"Bulk {n}")

    def one_fails(request):
        return answer if b'"I_10_220"' in request.content else None

    hub.replies.append(("graphql", one_fails))
    store, c = MiniStore(), hub.connector()
    for _ in range(3):      # it stays on the list, and nobody is told that all is well
        with pytest.raises(Unfinished) as e:
            store.run(c.sync(store.cursor, store.incarnation))
        assert str(e.value).split(" (")[0] == "could not read issues/220 of github:repo:10"
        assert sum(i.title.startswith("Bulk") for i in store.items.values()) == 250
        assert any(x.rel == "closes" for x in store.links)
        hub.tick(3600)
    hub.replies.clear()
    hub.repos[10]["more"][220]["parent"] = (10, 1)
    store.run(c.sync(store.cursor, store.incarnation))
    assert "part_of" in {x.rel for x in store.links}
    assert not json.loads(store.cursor)["repos"]["10"]["retry"]


def test_a_failing_record_survives_a_crash_on_the_retry_list(hub):
    hub.replies.append(("graphql", lambda r: httpx.Response(502) if b'"I_10_2"' in r.content else None))
    store, c = MiniStore(), hub.connector()
    with pytest.raises(Unfinished):
        store.run(c.sync(None, store.incarnation))
    hub.replies.clear()
    hub.tick(7200)
    hub.replies.append(("graphql", lambda r: hub.tick(400) and None))    # so the readers are read again first
    for batch in hub.connector().sync(store.cursor, store.incarnation):
        if batch.items:
            break           # the worker dies before this batch is stored
        store.apply(batch)
        refreshed = bool(batch.containers)
    assert refreshed
    assert "issues/2" in json.loads(store.cursor)["repos"]["10"]["retry"]


def test_a_comment_we_cannot_make_sense_of_does_not_stop_the_others(hub):
    cid = hub.comment(10, 1, "odd one")
    hub.comment(10, 1, "last one")
    del hub.repos[10]["comments"][cid]["issue_url"]
    store, c = MiniStore(), hub.connector()
    with pytest.raises(Unfinished, match=f"issues/comments/{cid}"):
        store.run(c.sync(None, store.incarnation))
    assert "last one" in store.visible_text(ASHA) and "github:doc:10/README.md" in store.items


def test_one_unreadable_document_is_tried_again_without_a_push(hub):
    hub.repos[10]["files"] = {f"docs/{n:02}.md": f"page {n}" for n in range(25)}
    bad = sha("page 7")
    hub.replies.append(("graphql", lambda r: httpx.Response(502) if bad.encode() in r.content else None))
    store, c = MiniStore(), hub.connector()
    for _ in range(2):
        with pytest.raises(Unfinished) as e:
            store.run(c.sync(store.cursor, store.incarnation))
        assert str(e.value) == "could not read 1 documents of github:repo:10"
        hub.tick(3600)
    assert sum(i.kind == "document" for i in store.items.values()) == 24
    hub.replies.clear()
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:doc:10/docs/07.md" in store.items


def test_repositories_after_several_broken_ones_are_still_read(hub):
    for i in range(8):
        hub.repo(30 + i, f"r{i}", True, ["asha"])
        hub.issue(30 + i, 1, "t")
    hub.replies.append((r"/repos/acme/r[0123]/issues$", lambda r: httpx.Response(502)))
    store = MiniStore()
    with pytest.raises(Unfinished, match=r"issues of github:repo:30 \(502\), issues of github:repo:31"):
        store.run(hub.connector().sync(None, store.incarnation))
    assert {f"github:issue:{30 + i}/1" for i in range(4, 8)} <= set(store.items)


def test_when_github_is_down_the_run_ends_at_once(hub):
    for i in range(8):
        hub.repo(30 + i, f"r{i}", True, ["asha"])
    store, c = synced(hub)
    before = set(store.items)
    hub.replies.append((r"/repos/|rate_limit|graphql", lambda r: httpx.Response(502)))
    hub.log.clear()
    with pytest.raises(HttpError):
        store.run(c.sync(store.cursor, store.incarnation))
    assert len(hub.log) < 20 and set(store.items) == before


# Issues that leave

def test_known_numbers_are_kept_as_ranges():
    ranges: list = []
    order = [5, 1, 3, 2, 9, 4, 8, 3]
    assert [add_number(ranges, n) for n in order] == [True] * 7 + [False]
    assert ranges == [[1, 5], [8, 9]]


@pytest.mark.parametrize("opened", [0, 1])
def test_a_transferred_issue_leaves_with_its_comments_at_the_next_sync(hub, opened):
    hub.issue(20, 2, "Settlement with Initech")
    hub.issue(20, 3, "Another")
    hub.comment(20, 2, "Offer them a million")
    store, c = synced(hub)
    store.run(c.access(sweep=False))
    assert "Initech" in store.visible_text(BEN)
    hub.tick(600)
    # Transferred to the private acme/api. What people opened in the meantime must not hide that.
    del hub.repos[20]["issues"][2]
    hub.repos[20]["comments"].clear()
    hub.issue(10, 3, "Settlement with Initech")
    hub.tick()
    for n in range(opened):
        hub.issue(20, 4 + n, "New")
    store.run(c.sync(store.cursor, store.incarnation))
    text = store.visible_text(BEN)
    assert "Initech" not in text and "million" not in text and "Another" in text
    assert "Initech" in store.visible_text(ASHA)


def test_an_issue_opened_while_the_sync_runs_does_not_hide_one_that_left(hub):
    hub.issue(20, 2, "Secret after all")
    store, c = synced(hub)
    hub.tick(600)
    del hub.repos[20]["issues"][2]
    hub.replies.append(("site/issues$", lambda r: hub.issue(20, 3, "New") and None
                        if 3 not in hub.repos[20]["issues"] else None))
    store.run(c.sync(store.cursor, store.incarnation))
    assert "Secret" not in store.visible_text(BEN) and "github:issue:20/3" in store.items


def test_an_issue_opened_while_the_sync_runs_is_no_reason_to_list_them_all(hub):
    store, c = synced(hub)
    hub.tick(600)
    hub.replies.append(("site/issues$", lambda r: hub.issue(20, 3, "New") and None
                        if 3 not in hub.repos[20]["issues"] else None))
    hub.log.clear()
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:issue:20/3" in store.items and hub.log.count("/repos/acme/site/issues") == 1


@pytest.mark.parametrize("extra", [5, -1])
def test_a_count_that_never_matches_costs_one_listing_not_one_each_time(hub, extra):
    hub.uncounted_issues = extra
    store, c = synced(hub)
    for _ in range(2):
        hub.tick(600)
        store.run(c.sync(store.cursor, store.incarnation))
    hub.log.clear()
    before = set(store.items)
    store.run(c.sync(store.cursor, store.incarnation))
    assert hub.log.count("/repos/acme/site/issues") == 1 and set(store.items) == before
    del hub.repos[20]["issues"][1]
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:issue:20/1" not in store.items


# Cost

def test_a_sync_after_an_access_check_costs_nothing_when_nothing_happened(hub):
    store, c = synced(hub)
    for _ in range(3):
        hub.tick(300)
        store.run(c.access(sweep=False))
        store.run(c.sync(store.cursor, store.incarnation))
    hub.tick(300)
    hub.log.clear()
    hub.counted.clear()
    batches = list(c.sync(store.cursor, store.incarnation))
    assert hub.counted == ["/graphql"]                              # the count of issues
    assert not any("collaborators" in p or "trees" in p for p in hub.log)
    assert not any(b.items or b.containers for b in batches)
    hub.counted.clear()
    store.run(c.access(sweep=False))
    assert hub.counted == ["/graphql"]                              # verified emails


def test_a_sync_that_builds_on_an_access_check_keeps_emails_and_reads_old_lists_again(hub):
    store, c = synced(hub)
    store.run(c.access(sweep=False))
    hub.repos[10]["readers"] = ["asha"]
    hub.tick(600)
    hub.issue(10, 9, "Plan without the contractor")
    for batch in c.sync(store.cursor, store.incarnation):
        store.apply(batch)
        assert "Plan without" not in store.visible_text(CLEO)
    assert "Plan without" in store.visible_text(ASHA)
    assert store.principals[ASHA].email == "asha@acme.test" and store.principals[ASHA].email_verified


def test_a_sync_does_not_build_on_an_access_check_the_store_did_not_finish(hub):
    store, c = synced(hub)
    c = hub.connector()
    hub.tick()
    hub.repos[20]["json"] |= {"private": True, "visibility": "private"}
    check = c.access(sweep=False)
    for _ in range(3):
        next(check)                         # read, but never stored
    hub.issue(20, 9, "Now secret")
    for batch in c.sync(store.cursor, store.incarnation):
        store.apply(batch)
        assert "Now secret" not in store.visible_text(BEN)
    assert "Now secret" in store.visible_text(ASHA)


def test_the_operator_hears_of_a_check_that_takes_too_long(hub, caplog):
    store, c = synced(hub)

    def slow(request):
        hub.time += 1500

    hub.replies.append(("collaborators", slow))
    with pytest.raises(Unfinished, match="reader lists in time"):
        store.run(c.access(sweep=False))
    assert "2 of 2 repositories were checked" in caplog.text and store.can_open(ASHA, API_REPO)


# Only a list's own answer closes it

@pytest.mark.parametrize("status", [403, 404, 410])
def test_a_refused_graphql_query_deletes_nothing(hub, status):
    store, c = synced(hub)
    before = set(store.items)
    hub.tick(600)
    hub.issue(10, 3, "New one")
    hub.repos[10]["files"]["docs/new.md"] = "text"
    hub.replies.append(("graphql", lambda r: httpx.Response(status, json={})))
    for _ in range(2):
        with pytest.raises(Unfinished):
            store.run(c.sync(store.cursor, store.incarnation))
        with pytest.raises(Unfinished):
            store.run(c.access())
        assert before <= set(store.items)
        hub.tick(600)
    hub.replies.clear()
    store.run(c.sync(store.cursor, store.incarnation))
    assert before | {"github:issue:10/3", "github:doc:10/docs/new.md"} <= set(store.items)


@pytest.mark.parametrize("path, prefix", [
    ("api/issues$", "github:issue:10/"), ("api/issues/comments", "github:comment:"),
    ("api/pulls/comments", "github:review_comment:"), ("api/git/trees/", "github:doc:10/")])
def test_a_refused_list_drops_only_what_it_held(hub, path, prefix):
    store, c = synced(hub)
    mine = {i for i in store.items if ":20/" not in i}
    held = {i for i in mine if i.startswith(prefix)}
    if prefix.startswith("github:issue"):
        held |= {i for i in mine if i.startswith("github:review:")}
    hub.tick(600)
    hub.repos[10]["files"]["docs/new.md"] = "text"
    hub.replies.append((path, lambda r: httpx.Response(403, json={})))
    with pytest.raises(Unfinished):
        store.run(c.sync(store.cursor, store.incarnation))
    assert held and mine & set(store.items) == mine - held


def test_a_refused_folder_of_a_large_tree_deletes_no_documents(hub):
    store, c = synced(hub)
    before = {i for i in store.items if i.startswith("github:doc:10/")}
    hub.tick(600)
    hub.repos[10]["files"]["docs/new.md"] = "text"

    def tree(request):
        if request.url.path.endswith("/folder"):
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"truncated": "recursive" in request.url.params, "sha": "s", "tree": [
            {"path": "docs", "type": "tree", "mode": "040000", "sha": "folder"}]})

    hub.replies.append(("api/git/trees/", tree))
    with pytest.raises(Unfinished, match="documents of github:repo:10"):
        store.run(c.sync(store.cursor, store.incarnation))
    assert before and before <= set(store.items)


def test_a_document_that_comes_back_empty_handed_is_kept_and_tried_again(hub):
    store, c = synced(hub)
    hub.tick(600)
    hub.repos[10]["files"]["README.md"] = "# API v2"

    def no_blob(request):
        if b"query Files" not in request.content or b"README.md" not in request.content:
            return None
        n = len([k for k in json.loads(request.content)["variables"] if k[0] == "o" and k[1:].isdigit()])
        return httpx.Response(200, json={"data": {"repository": {
            "ref": None, **{f"b{i}": None for i in range(n)}}}})

    hub.replies.append(("graphql", no_blob))
    with pytest.raises(Unfinished, match="1 documents"):
        store.run(c.sync(store.cursor, store.incarnation))
    assert "github:doc:10/README.md" in store.items
    hub.replies.clear()
    hub.tick(600)
    store.run(c.sync(store.cursor, store.incarnation))
    assert "v2" in store.items["github:doc:10/README.md"].body


def test_text_cut_on_doubt_says_so(hub):
    text = '`<!--` and [x](u "<!--")\n\nrest'
    hub.issue(10, 3, "New one")
    hub.repos[10]["issues"][3]["body"] = text
    hub.repos[10]["files"]["docs/cut.md"] = text
    store, _ = synced(hub)
    for id in "github:issue:10/3", "github:doc:10/docs/cut.md":
        assert store.items[id].properties["truncated"] is True and "rest" not in store.items[id].body
    assert "truncated" not in store.items["github:issue:10/1"].properties
