"""Recorded-style Jira Cloud replies for the connector tests."""

import json
import re
from urllib.parse import parse_qs, urlparse

import httpx

SITE = "acme.atlassian.net"


def adf(*paragraphs: str) -> dict:
    return {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]} for text in paragraphs],
    }


ANN = {"accountId": "a1", "displayName": "Ann", "emailAddress": "Ann@Acme.com", "accountType": "atlassian"}
BOB = {"accountId": "b2", "displayName": "Bob", "accountType": "atlassian"}
BOT = {"accountId": "bot", "displayName": "Automation", "accountType": "app"}

LOG = "\n".join(f"2026-01-02 10:00:0{i} ERROR worker failed step {i}" for i in range(8))

ISSUES = [
    {
        "id": "10001",
        "key": "ABC-1",
        "fields": {
            "summary": "Login fails",
            "description": adf("Users cannot log in.", "Started after the SSO change."),
            "project": {"key": "ABC", "name": "Alpha"},
            "issuetype": {"name": "Bug"},
            "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
            "priority": {"name": "High"},
            "resolution": None,
            "labels": ["sso", "login"],
            "components": [{"name": "Auth"}],
            "fixVersions": [{"name": "2.1", "releaseDate": "2026-02-01"}, {"name": "2.2"}],
            "created": "2026-01-01T09:00:00.000+0000",
            "updated": "2026-01-02T10:00:00.000+0000",
            "duedate": "2026-01-20",
            "assignee": ANN,
            "reporter": BOB,
            "customfield_10016": 5,
            "parent": {"id": "10000", "key": "ABC-0", "fields": {"summary": "Auth epic"}},
            "issuelinks": [
                {"type": {"name": "Blocks", "outward": "blocks", "inward": "is blocked by"},
                 "outwardIssue": {"id": "10002", "key": "ABC-2", "fields": {"summary": "Session cache"}}},
                {"type": {"name": "Relates", "outward": "relates to", "inward": "relates to"},
                 "inwardIssue": {"id": "20001", "key": "XYZ-9", "fields": {"summary": "Other project"}}},
            ],
            "attachment": [{"id": "900", "filename": "trace.txt", "content": f"https://{SITE}/rest/api/3/attachment/content/900"}],
            # Two of three comments come with the issue; the rest is fetched.
            "comment": {
                "total": 3,
                "comments": [
                    {"id": "c1", "author": ANN, "body": adf("Reproduced on staging."),
                     "created": "2026-01-01T10:00:00.000+0000", "updated": "2026-01-01T10:00:00.000+0000"},
                    {"id": "c2", "author": BOT, "body": adf("Build 42 deployed."),
                     "created": "2026-01-01T11:00:00.000+0000", "updated": "2026-01-01T11:00:00.000+0000"},
                ],
            },
        },
    },
    {
        "id": "10002",
        "key": "ABC-2",
        "fields": {
            "summary": "Session cache",
            "description": None,
            "project": {"key": "ABC", "name": "Alpha"},
            "issuetype": {"name": "Task"},
            "status": {"name": "Done", "statusCategory": {"key": "done"}},
            "priority": {"name": "Low"},
            "resolution": {"name": "Fixed"},
            "labels": [],
            "components": [],
            "fixVersions": [],
            "created": "2026-01-01T08:00:00.000+0000",
            "updated": "2026-01-03T10:00:00.000+0000",
            "duedate": None,
            "assignee": None,
            "reporter": ANN,
            "issuelinks": [],
            "attachment": [],
            "comment": {"total": 0, "comments": []},
        },
    },
]
MORE_COMMENTS = {
    "10001": [
        {"id": "c3", "author": BOB, "body": adf("Root cause found.", LOG, "Fixed in config."),
         "created": "2026-01-02T09:00:00.000+0000", "updated": "2026-01-02T09:30:00.000+0000"},
    ],
}
CHANGELOGS = {
    "10001": [
        {"id": "h1", "author": BOB, "created": 1767261600000,
         "items": [{"field": "status", "fromString": "To Do", "toString": "In Progress"},
                   {"field": "labels", "fromString": "", "toString": "sso"}]},
        {"id": "h2", "author": ANN, "created": 1767265200000,
         "items": [{"field": "assignee", "fromString": "", "toString": "Ann"}]},
    ],
    "10002": [
        {"id": "h3", "author": ANN, "created": 1767430800000,
         "items": [{"field": "resolution", "fromString": None, "toString": "Fixed"}]},
    ],
}
PROJECTS = [{"key": "ABC", "name": "Alpha"}, {"key": "XYZ", "name": "Other"}]


class FakeJira:
    def __init__(self, issues=None):
        self.issues = issues if issues is not None else ISSUES
        self.calls: list[tuple[str, str, dict, dict | None]] = []
        self.fail: dict[str, int] = {}
        self.time_zone = "Asia/Kolkata"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        params = {key: values[-1] for key, values in parse_qs(url.query).items()}
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, url.path, params, body))
        for prefix, status in self.fail.items():
            if url.path.startswith(prefix):
                return httpx.Response(status, json={"errorMessages": ["nope"]})
        path = url.path
        if path == "/rest/api/3/myself":
            return httpx.Response(200, json={"accountId": "me", "displayName": "Me", "emailAddress": "me@acme.com", "timeZone": self.time_zone})
        if path == "/rest/api/3/search/approximate-count":
            return httpx.Response(200, json={"count": len(self.issues)})
        if path == "/rest/api/3/search/jql":
            return self._search(params)
        match = re.fullmatch(r"/rest/api/3/issue/(\d+)/comment", path)
        if match:
            rows = MORE_COMMENTS.get(match.group(1), [])
            start = int(params.get("startAt", 0))
            inline = next((len(i["fields"]["comment"]["comments"]) for i in self.issues if i["id"] == match.group(1)), 0)
            everything = [c for i in self.issues if i["id"] == match.group(1) for c in i["fields"]["comment"]["comments"]] + rows
            page = everything[start : start + 1]  # one per page, to test paging
            return httpx.Response(200, json={"startAt": start, "maxResults": 1, "total": len(everything), "comments": page, "_inline": inline})
        if path == "/rest/api/3/changelog/bulkfetch":
            return self._changelogs(body or {})
        if path == "/rest/api/3/project/search":
            return httpx.Response(200, json={"values": PROJECTS, "isLast": True})
        return httpx.Response(404, json={"errorMessages": [f"no route {path}"]})

    def _search(self, params):
        jql = params.get("jql", "")
        keys = re.search(r"key in \(([^)]*)\)", jql)
        rows = self.issues
        if keys:
            wanted = {key.strip() for key in keys.group(1).split(",")}
            rows = [issue for issue in rows if issue["key"] in wanted]
        token = params.get("nextPageToken")
        start = int(token) if token else 0
        page = rows[start : start + 1]
        reply = {"issues": [json.loads(json.dumps(issue)) for issue in page]}
        if start + 1 < len(rows):
            reply["nextPageToken"] = str(start + 1)
        return httpx.Response(200, json=reply)

    def _changelogs(self, body):
        ids = [str(value) for value in body.get("issueIdsOrKeys") or []]
        # One history per page, so an issue's histories span pages.
        flat = [(issue_id, history) for issue_id in ids for history in CHANGELOGS.get(issue_id, [])]
        start = int(body.get("nextPageToken") or 0)
        page = flat[start : start + 1]
        reply = {"issueChangeLogs": [{"issueId": issue_id, "changeHistories": [history]} for issue_id, history in page]}
        if start + 1 < len(flat):
            reply["nextPageToken"] = str(start + 1)
        return httpx.Response(200, json=reply)
