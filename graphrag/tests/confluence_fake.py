"""Recorded-style Confluence Cloud replies for the connector tests."""

from urllib.parse import parse_qs, urlparse

import httpx

SITE = "acme.atlassian.net"

SEARCH = [
    {"id": "101", "type": "page", "status": "current", "title": "Login runbook",
     "space": {"key": "ENG", "name": "Engineering"},
     "version": {"number": 3, "when": "2026-01-02T10:00:00.000Z"}},
    {"id": "202", "type": "blogpost", "status": "current", "title": "Release notes",
     "space": {"key": "ENG", "name": "Engineering"},
     "version": {"number": 1, "when": "2026-01-03T10:00:00.000Z"}},
]
DETAILS = {
    "101": {"id": "101", "status": "current", "title": "Login runbook", "spaceId": "9", "parentId": "100",
            "authorId": "u1", "ownerId": "u2", "createdAt": "2026-01-01T09:00:00.000Z",
            "version": {"number": 3, "createdAt": "2026-01-02T10:00:00.000Z", "authorId": "u2"},
            "body": {"storage": {"value": (
                "<p>See ABC-12 and TC-5 and CVE-2022-1234 and "
                '<a href="https://acme.zendesk.com/agent/tickets/1001">ticket</a></p>'
                "<ul><li>step one</li></ul>")}}},
    "202": {"id": "202", "status": "current", "title": "Release notes", "spaceId": "9",
            "authorId": "u3", "createdAt": "2026-01-03T09:00:00.000Z",
            "version": {"number": 1, "createdAt": "2026-01-03T10:00:00.000Z", "authorId": "u3"},
            "body": {"storage": {"value": "<p>Shipped.</p>"}}},
}
FOOTER = {
    "101": [
        {"id": "501", "status": "current", "version": {"authorId": "u1", "createdAt": "2026-01-02T11:00:00.000Z"},
         "body": {"storage": {"value": "<p>Works now</p>"}}},
        {"id": "502", "status": "current", "version": {"authorId": "u2", "createdAt": "2026-01-02T12:00:00.000Z"},
         "body": {"storage": {"value": "<p> </p>"}}},
    ],
}
INLINE = {
    "101": [
        {"id": "503", "status": "current", "resolutionStatus": "open",
         "version": {"authorId": "u3", "createdAt": "2026-01-02T13:00:00.000Z"},
         "body": {"storage": {"value": "<p>Typo here</p>"}}},
    ],
}
LABELS = {"101": [{"name": "runbook"}, {"name": "sso"}]}
ATTACHMENTS = {"101": [{"id": "att9", "title": "shot.png", "downloadLink": "/download/attachments/101/shot.png"}]}
USERS = {
    "u1": {"accountId": "u1", "displayName": "Ann", "email": "Ann@Acme.com"},
    "u2": {"accountId": "u2", "displayName": "Bob", "email": "bob@acme.com"},
    "u3": {"accountId": "u3", "displayName": "Cy", "email": ""},
}
COMMENT_SEARCH = [
    {"id": "503", "type": "comment", "container": {"id": "101", "type": "page"}},
    {"id": "9", "type": "comment", "container": {"id": "777", "type": "attachment"}},
]


class FakeConfluence:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.details = {key: dict(value) for key, value in DETAILS.items()}
        self.footer = {key: list(value) for key, value in FOOTER.items()}
        self.fail: dict[str, int] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        path = url.path
        self.calls.append((path, query))
        assert request.headers["authorization"].startswith("Basic ")
        for fragment, status in self.fail.items():
            if fragment in path:
                return httpx.Response(status, json={"message": "nope"})
        if url.netloc != SITE:
            return httpx.Response(404, json={"message": f"unexpected host {url.netloc}"})
        if path == "/wiki/rest/api/user/current":
            return httpx.Response(200, json={"accountId": "me", "displayName": "Me", "email": "me@acme.com"})
        if path == "/wiki/rest/api/content/search":
            cql = query["cql"]
            if cql.startswith("type = comment"):
                return httpx.Response(200, json={"results": COMMENT_SEARCH, "_links": {}})
            if cql.startswith("id in ("):
                ids = cql[len("id in ("):-1].split(",")
                return httpx.Response(200, json={"results": [r for r in SEARCH if r["id"] in ids], "_links": {}})
            if "cursor" not in query:
                return httpx.Response(200, json={
                    "results": SEARCH[:1],
                    "_links": {"base": f"https://{SITE}/wiki", "next": "/rest/api/content/search?cursor=n2&cql=x"},
                })
            return httpx.Response(200, json={"results": SEARCH[1:], "_links": {"base": f"https://{SITE}/wiki"}})
        if path == "/wiki/rest/api/search":
            return httpx.Response(200, json={"totalSize": 7, "results": []})
        if path == "/wiki/rest/api/user":
            user = USERS.get(query.get("accountId", ""))
            return httpx.Response(200, json=user) if user else httpx.Response(404, json={"message": "no user"})
        if path == "/rest/api/3/project/search":
            return httpx.Response(200, json={"values": [{"key": "ABC"}], "isLast": True})
        if path == "/wiki/api/v2/spaces":
            if "cursor" not in query:
                return httpx.Response(200, json={"results": [{"key": "ENG", "name": "Engineering"}],
                                                 "_links": {"next": "/wiki/api/v2/spaces?cursor=s2"}})
            return httpx.Response(200, json={"results": [{"key": "OPS", "name": "Operations"}], "_links": {}})
        parts = path.split("/")
        # /wiki/api/v2/{pages|blogposts}/{id}[/{what}]
        if len(parts) >= 6 and parts[1:4] == ["wiki", "api", "v2"] and parts[4] in ("pages", "blogposts"):
            content_id = parts[5]
            kind = "page" if parts[4] == "pages" else "blogpost"
            detail = self.details.get(content_id)
            if detail is None or next(r["type"] for r in SEARCH if r["id"] == content_id) != kind:
                return httpx.Response(404, json={"message": "not found"})
            what = parts[6] if len(parts) > 6 else ""
            if not what:
                return httpx.Response(200, json=detail)
            table = {
                "footer-comments": self.footer,
                "inline-comments": INLINE,
                "labels": LABELS,
                "attachments": ATTACHMENTS,
            }.get(what)
            if table is not None:
                return httpx.Response(200, json={"results": table.get(content_id, []), "_links": {}})
        return httpx.Response(404, json={"message": f"unexpected {path}"})
