"""An in-memory Linear workspace behind a small GraphQL executor.

It knows the types in schema_excerpt.json, taken from Linear's public schema. A query that asks for a field or
argument the schema lacks fails, and so does one over the documented limit of 10,000 complexity points.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from math import ceil
from pathlib import Path
from typing import Any

import httpx

SCHEMA = json.loads((Path(__file__).parent / "schema_excerpt.json").read_text(encoding="utf8"))
TOKEN = re.compile(r'"[^"]*"|\$?\w+|[{}()\[\]:!=]')


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Refused(Exception):
    pass


class Parser:
    def __init__(self, query: str, variables: dict[str, Any]) -> None:
        self.tokens, self.vars, self.i = TOKEN.findall(query), variables, 0

    def take(self) -> str:
        self.i += 1
        return self.tokens[self.i - 1]

    def peek(self) -> str:
        return self.tokens[self.i]

    def operation(self) -> tuple[str, list]:
        assert self.take() == "query"
        name = self.take()
        while self.peek() != "{":       # variable definitions
            self.take()
        return name, self.selection()

    def selection(self) -> list:
        assert self.take() == "{"
        fields = []
        while self.peek() != "}":
            name, args, inner = self.take(), {}, None
            if self.peek() == "(":
                self.take()
                while self.peek() != ")":
                    key = self.take()
                    assert self.take() == ":"
                    args[key] = self.value()
                self.take()
            if self.peek() == "{":
                inner = self.selection()
            fields.append((name, args, inner))
        self.take()
        return fields

    def value(self) -> Any:
        token = self.take()
        if token == "{":
            out = {}
            while self.peek() != "}":
                key = self.take()
                assert self.take() == ":"
                out[key] = self.value()
            self.take()
            return out
        if token.startswith("$"):
            return self.vars.get(token[1:])
        if token.isdigit():
            return int(token)
        return {"true": True, "false": False, "null": None}.get(token, token.strip('"'))


def complexity(fields: list, times: float = 1) -> float:
    """0.1 a property, 1 an object, and a connection multiplies its children by its page size."""
    total = 0.0
    for name, args, inner in fields:
        if inner is None:
            total += 0.1 * times
        elif any(f[0] == "nodes" for f in inner):
            nodes = next(f for f in inner if f[0] == "nodes")
            total += complexity([nodes], times * (args.get("first") or 50))
        elif name == "pageInfo":
            total += 1.2
        else:
            total += times + complexity(inner, times)
    return total


class Workspace:
    TABLES = {"User": "users", "Team": "teams", "Project": "projects", "Issue": "issues",
              "Comment": "comments", "Document": "documents", "ProjectUpdate": "updates"}

    def __init__(self, clock) -> None:
        self.clock = clock
        for table in self.TABLES.values():
            setattr(self, table, {})
        self.broken: set[str] = set()       # operation, or "operation:id", that answers with an error
        self.replies: list = []             # served before anything else
        self.calls: list[tuple[str, dict]] = []
        self.auth: list[str] = []
        self.costs: dict[str, int] = {}
        self.queries: dict[str, str] = {}
        self.hidden: set[str] = set()       # teams the key cannot see
        self.page_limit = 250
        self.latency = 0.05     # seconds, so that no two answers carry the same time
        self.headers: dict[str, str] = {}   # sent with every good answer

    # Building the workspace. Every change moves updatedAt, as Linear does for meaningful changes.
    def put(self, table: str, id: str, **fields: Any) -> str:
        rows = getattr(self, table)
        now = iso(self.clock.now)
        defaults: dict[str, Any] = {"id": id, "createdAt": now, "url": f"https://linear.app/acme/{table}/{id}"}
        rows[id] = {**defaults, **rows.get(id, {}), "updatedAt": now, **fields}
        return id

    def user(self, id: str, **f: Any) -> str:
        return self.put("users", id, **{"name": id.title(), "displayName": id, "email": f"{id}@acme.test",
                                        "active": True, "guest": False, "app": False} | f)

    def team(self, id: str, visibility: str, members: list[str]) -> str:
        return self.put("teams", id, name=f"Team {id}", key=id.upper(), visibility=visibility,
                        members=members)

    def project(self, id: str, teams: list[str], **f: Any) -> str:
        return self.put("projects", id, **{"name": f"Project {id}", "teams": teams, "description": "",
                                           "status": {"name": "Planned"}} | f)

    def issue(self, id: str, team: str, **f: Any) -> str:
        return self.put("issues", id, **{"title": f"Issue {id}", "identifier": f"{team.upper()}-{id[1:]}",
                                         "team": team, "state": {"name": "Todo"},
                                         "priorityLabel": "High"} | f)

    def comment(self, id: str, body: str, user: str = "ann", **target: Any) -> str:
        return self.put("comments", id, body=body, user=user, **target)

    def document(self, id: str, **f: Any) -> str:
        return self.put("documents", id, **{"title": f"Doc {id}", "content": f"text of {id}",
                                            "isWorkspaceLevel": False} | f)

    def update(self, id: str, project: str, body: str) -> str:
        return self.put("updates", id, project=project, body=body, health="onTrack", user="ann")

    def share(self, issue: str, *users: str, count: int | None = None) -> None:
        # Not a change of updatedAt: the docs don't promise one, so the connector must not need it.
        self.issues[issue]["sharedAccess"] = {"isShared": bool(users), "sharedWithUsers": list(users),
                                              "sharedWithCount": len(users) if count is None else count}

    # Serving it.
    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.auth.append(request.headers["authorization"])
        body = json.loads(request.content)
        name, fields = Parser(body["query"], body["variables"]).operation()
        self.calls.append((name, body["variables"]))
        self.queries[name] = body["query"]
        self.clock.now += self.latency
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            if reply is not None:
                return reply
        self.costs[name] = max(self.costs.get(name, 0), ceil(complexity(fields)))
        try:
            if self.costs[name] > 10_000:
                raise Refused("Query too complex")
            if self.broken & {name, f"{name}:{body['variables'].get('id')}"}:
                raise Refused("broken by the test: SECRET")
            return httpx.Response(200, headers=self.headers,
                                  json={"data": self._select("Query", {}, fields)})
        except Refused as e:
            errors = [{"message": str(e), "extensions": {"code": "INVALID_INPUT"}}]
            return httpx.Response(200, json={"data": None, "errors": errors})

    def _select(self, type_: str, row: dict, fields: list) -> dict:
        out = {}
        for name, args, inner in fields:
            spec = SCHEMA[type_].get(name)
            if spec is None or set(args) - set(spec.get("args", ())):
                raise Refused(f"Cannot query {type_}.{name}({', '.join(args)})")
            kind = spec["type"]
            if (kind in SCHEMA) != (inner is not None):
                raise Refused(f"{type_}.{name} needs the opposite of what it got: a selection")
            value = self._value(type_, row, name, args)
            if kind.endswith("Connection"):
                out[name] = self._page(kind.removesuffix("Connection"), value, args, inner)
            elif isinstance(value, list) and inner:
                out[name] = [self._select(kind, self._row(kind, v), inner) for v in value]
            elif inner:
                out[name] = None if value is None else self._select(kind, self._row(kind, value), inner)
            else:
                out[name] = value
        return out

    def _row(self, kind: str, value: Any) -> dict:
        return value if isinstance(value, dict) else getattr(self, self.TABLES[kind])[value]

    def _value(self, type_: str, row: dict, name: str, args: dict) -> Any:
        if type_ == "Query":
            if name.endswith("s"):
                return list(getattr(self, {"projectUpdates": "updates"}.get(name, name)).values())
            found = getattr(self, {"projectUpdate": "updates"}.get(name, name + "s")).get(args["id"])
            if not found or found["id"] in self.hidden:
                raise Refused("Entity not found")
            return found
        if name == "comments":
            # Issue.comments includes inline comments on the description, whose own `issue` is null.
            target = type_[0].lower() + type_[1:]
            return [c for c in self.comments.values()
                    if row["id"] in (c.get(target), (c.get("documentContent") or {}).get(target))]
        if name == "sharedAccess":
            return row.get(name) or {"isShared": False, "sharedWithUsers": [], "sharedWithCount": 0}
        if name == "parentId":
            return row.get("parentId")
        return row.get(name, [] if SCHEMA[type_][name]["type"].endswith("Connection") else None)

    def _page(self, kind: str, values: list, args: dict, inner: list) -> dict:
        rows = [self._row(kind, v) for v in values]
        rows = [r for r in rows if self._listed(kind, r, args)]
        if kind != "Comment" and args.get("orderBy"):
            assert args["orderBy"] in ("createdAt", "updatedAt")
        order = args.get("orderBy") or "createdAt"
        if rows and all(order in r for r in rows):
            rows.sort(key=lambda r: (r[order], r["id"]), reverse=True)
        after = args.get("after")
        if after:       # a keyset cursor: "<order value>|<id>"
            rows = [r for r in rows if (r.get(order, ""), r.get("id", "")) < tuple(after.split("|"))] \
                if rows and all(order in r for r in rows) else rows[int(after.split("|")[1]):]
        first = min(args.get("first") or 50, self.page_limit)
        page, more = rows[:first], len(rows) > first
        end = f"{page[-1][order]}|{page[-1]['id']}" if page and order in page[-1] else (
            f"n|{first + (int(after.split('|')[1]) if after else 0)}" if page else None)
        out: dict[str, Any] = {}
        for name, _, sub in inner:
            if name == "nodes":
                out[name] = [self._select(kind, r, sub) for r in page]
            elif name == "pageInfo":
                info = {"hasNextPage": more, "endCursor": end}
                out[name] = {f[0]: info[f[0]] for f in sub}
            else:
                raise Refused(f"unknown connection field {name}")
        return out

    def _listed(self, kind: str, row: dict, args: dict) -> bool:
        team = row["id"] if kind == "Team" else row.get("team")
        if kind == "Comment" and row.get("issue"):
            team = self.issues[row["issue"]]["team"]
        if team in self.hidden:
            return False
        if row.get("archivedAt") and not args.get("includeArchived"):
            return False
        if kind == "User" and not row["active"] and not args.get("includeDisabled"):
            return False
        for field, test in (args.get("filter") or {}).items():
            if f"{kind}Filter" in SCHEMA and field not in SCHEMA[f"{kind}Filter"]:
                raise Refused(f"unknown filter {field}")
            if field == "updatedAt" and not row["updatedAt"] >= test["gte"]:
                return False
            if field == "id" and row["id"] not in test["in"]:
                return False
            if field == "team" and row.get("team") not in test["id"]["in"]:
                return False
            if field == "hasSharedUsers":
                if bool((row.get("sharedAccess") or {}).get("isShared")) != test["eq"]:
                    return False
        return True
