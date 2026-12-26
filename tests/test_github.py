"""The GitHub connector against a fake server built from GitHub's published example responses.
Nothing here has run against a live account."""
from __future__ import annotations

import copy
import hashlib
import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from connector_store import MiniStore

from indexer.connectors.github import GitHubConnector, is_document, parse_codeowners
from indexer.connectors.http import HttpError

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
        self.token = "github_pat_x"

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
        r = {"json": shape("repository", id=rid, name=name, full_name=full, private=private,
                           visibility="private" if private else "public", default_branch="main",
                           html_url=f"https://github.com/{full}",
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
        path = request.url.path
        self.log.append(path)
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
        if rest == "issues/comments":
            return self.updated(request, repo["comments"])
        if rest == "pulls/comments":
            return self.updated(request, repo["review_comments"])
        if m := re.fullmatch(r"git/trees/(.+)", rest):
            return self.tree(repo, m[1])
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

    def tree(self, repo: dict, ref: str) -> httpx.Response:
        if ref == "main":
            if not repo["files"]:
                return httpx.Response(409, json={"message": "Git Repository is empty."})
            ref = sha(json.dumps(repo["files"], sort_keys=True))
            repo["trees"][ref] = dict(repo["files"])
        if ref not in repo["trees"]:
            return httpx.Response(404, json={"message": "Not Found"})
        entries = [{"path": p, "mode": "100644", "type": "blob", "size": len(t), "sha": sha(t), "url": ""}
                   for p, t in repo["trees"][ref].items()]
        return httpx.Response(200, json=shape("tree", sha=ref, tree=entries, truncated=False))

    def graphql(self, body: dict) -> httpx.Response:
        name = re.match(r"query (\w+)", body["query"])[1]
        v = body["variables"]
        done = {"hasNextPage": False, "endCursor": None}
        if name == "Emails":
            names = [i.removeprefix("U_") for i in v["ids"]]
            nodes = [{"databaseId": self.ids[n], "organizationVerifiedDomainEmails": self.emails.get(n, [])}
                     for n in names]
            return httpx.Response(200, json={"data": {"nodes": nodes}})
        if name == "Details":
            return httpx.Response(200, json={"data": {"nodes": [self.details(i) for i in v["ids"]]}})
        repo = next(r for r in self.repos.values() if r["json"]["full_name"] == f"{v['owner']}/{v['name']}")
        if name == "ReviewIds":
            nodes = [{"id": f"I_{n}", "number": n, "reviews": {"nodes": repo["more"][n]["reviews"],
                                                               "pageInfo": done}}
                     for n, row in repo["issues"].items() if "pull_request" in row]
            pulls = {"nodes": nodes, "pageInfo": done}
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
                    "reviews": {"nodes": more["reviews"],
                                "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        return {"__typename": "Issue", "id": node_id, "duplicateOf": ref(more["duplicate"]),
                "parent": ref(more["parent"]), "blockedBy": {"nodes": [ref(p) for p in more["blocked_by"]]}}


def sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


ASHA, BEN, OLU, CLEO, OUTSIDER = (f"github:user:{i}" for i in range(1, 6))
API_REPO, SITE = "github:repo:10", "github:repo:20"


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


def test_codeowners_and_document_rules():
    assert parse_codeowners("# note\n\n*.js  @a  b@c.test # why\n/x\\ y/ @b\n/none\n") == [
        {"path": "*.js", "owners": ["@a", "b@c.test"]}, {"path": "/x y/", "owners": ["@b"]},
        {"path": "/none", "owners": []}]
    for path in ("README", "readme.rst", "pkg/README.md", "docs/a/b.md", "web/doc/x.txt"):
        assert is_document(path), path
    for path in ("src/a.md", "docs/logo.png", "node_modules/x/README.md", "docs/x.py", "readme.exe"):
        assert not is_document(path), path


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
    hub.replies.clear()
    store.run(c.access(sweep=False))
    assert store.can_open(ASHA, API_REPO) and store.can_open("github:user:1149", API_REPO)


def test_unreadable_readers_hide_a_public_repository_too(hub):
    hub.replies.append(("site/collaborators", lambda r: httpx.Response(403, json={})))
    store, _ = synced(hub)
    assert not store.can_open(BEN, SITE)


def test_an_unreadable_member_list_makes_nobody_a_member(hub):
    hub.replies.append(("orgs/acme/members", lambda r: httpx.Response(403, json={})))
    store, _ = synced(hub)
    assert not store.can_open(BEN, SITE) and store.can_open(ASHA, SITE)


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


def test_going_private_during_a_long_backfill_is_noticed(hub):
    def slow_then_private(request):
        hub.time += 400
        hub.repos[20]["json"] |= {"private": True, "visibility": "private"}

    hub.replies.append(("api/pulls/comments", slow_then_private))
    store, _ = synced(hub)
    assert "Typo" in store.visible_text(ASHA) and "Typo" not in store.visible_text(BEN)


def test_access_sends_readers_first_and_no_content(hub):
    batches = list(hub.connector().access())
    assert not any(b.items or b.links or b.changes for b in batches)
    first_scan = next(i for i, b in enumerate(batches) if b.scans)
    assert all(b.scans and not b.containers for b in batches[first_scan:])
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


def test_access_finishes_while_a_sync_waits_for_its_rate_limit(hub):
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
    thread = threading.Thread(target=lambda: batches.extend(c.sync(store.cursor, store.incarnation)))
    thread.start()
    try:
        assert waiting.wait(20)
        hub.repos[10]["readers"] = ["asha"]
        store.run(c.access())
        assert not store.can_open(CLEO, API_REPO)
    finally:
        resume.set()
        thread.join(20)
    assert not thread.is_alive() and any(b.items for b in batches)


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


def test_an_incomplete_listing_deletes_nothing(hub):
    store, c = synced(hub)
    before = set(store.items)
    hub.repos[10]["comments"].clear()
    hub.replies.append(("api/pulls/comments", lambda r: httpx.Response(403, json={})))
    hub.tick()
    store.run(c.access())
    assert set(store.items) == before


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
    assert "github:issue:10/1" in sent and "github:issue:20/1" in sent      # the overlap rereads the newest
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

    hub.replies.append(("graphql", broken_details))
    store, c = synced(hub)
    assert "github:issue:10/1" not in store.items and "github:doc:10/README.md" in store.items
    hub.replies.clear()
    store.run(c.sync(store.cursor, store.incarnation))
    assert "github:issue:10/1" in store.items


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
