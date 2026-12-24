"""Zendesk as metadata only: the definition in connectors/definitions/zendesk.json
read by the generic REST adapter, against recorded Zendesk replies."""

import json
import os
import unittest
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx

from connectors.framework.definition import load_builtin
from connectors.framework.engine import SyncEngine
from connectors.framework.references import REFERENCES
from connectors.framework.rest_adapter import RestAdapter
from connectors.framework.source import DataSource

from test_connector_framework import FakeEmbeddings, FakeGraph, FakeStore

UTC = timezone.utc

USERS = {
    "11": {"id": 11, "name": "Ann Customer", "email": "Ann@Acme.com", "organization_id": 501, "role": "end-user"},
    "12": {"id": 12, "name": "Bob Agent", "email": "bob@support.example", "organization_id": None, "role": "agent"},
    "13": {"id": 13, "name": "No Mail", "email": "", "organization_id": None, "role": "agent"},
}
ORGS = {"501": {"id": 501, "name": "Acme", "domain_names": ["Acme.com"]}}
GROUPS = {"7": {"id": 7, "name": "Tier 2"}}

TICKETS = [
    {
        "id": 1001,
        "url": "https://acme.zendesk.com/api/v2/tickets/1001.json",
        "type": "incident",
        "subject": "Login fails",
        "description": "Customer cannot log in.",
        "status": "open",
        "priority": "high",
        "tags": ["login", "", "sso"],
        "custom_fields": [{"id": 9, "value": "eu"}, {"id": 10, "value": None}, {"name": "Tier", "value": "gold"}],
        "problem_id": None,
        "followup_ids": [2002],
        "via": {"source": {"from": {"ticket_id": 900}}},
        "requester_id": 11,
        "assignee_id": 12,
        "organization_id": 501,
        "group_id": 7,
        "created_at": "2026-01-01T09:00:00Z",
        "updated_at": "2026-01-02T10:00:00Z",
    },
    {
        "id": 1002,
        "subject": "Export slow",
        "description": "",
        "status": "pending",
        "priority": None,
        "tags": [],
        "requester_id": 99,
        "assignee_id": None,
        "organization_id": None,
        "group_id": None,
        "created_at": "2026-01-01T09:00:00Z",
        "updated_at": "2026-01-03T10:00:00Z",
    },
]
COMMENTS = {
    "1001": [
        {"id": 1, "body": "Customer cannot log in.", "public": True, "author_id": 11, "created_at": "2026-01-01T09:00:00Z",
         "attachments": [{"id": 77, "file_name": "screen.png", "content_url": "https://x/77"}]},
        {"id": 2, "body": "  Checking SSO logs  ", "public": False, "author_id": 13, "created_at": "2026-01-01T10:00:00Z",
         "attachments": []},
        {"id": 3, "body": "   ", "public": True, "author_id": 12, "attachments": [{"id": 78, "file_name": "x"}]},
    ],
    "1002": [{"id": 4, "body": "Export takes an hour", "author_id": 99}],
}
AUDITS = {
    "1001": [
        {"id": 5001, "author_id": 12, "created_at": "2026-01-01T11:00:00Z", "events": [
            {"field_name": "status", "previous_value": "new", "value": "open"},
            {"field_name": "assignee_id", "previous_value": None, "value": "12"},
            {"field_name": "tags", "value": ["x"]},
            {"type": "Comment"},
        ]},
    ],
}
LINKS = [
    {"issue_key": "ABC-12", "ticket_id": "1001"},
    {"issue_key": "not a key", "ticket_id": "1001"},
    {"issue_key": "XYZ-1", "ticket_id": "424242"},
]


class FakeZendesk:
    def __init__(self):
        self.calls = []
        self.link_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        path = url.path
        self.calls.append((path, query))
        assert request.headers["authorization"].startswith("Basic ")
        if path == "/api/v2/users/me.json":
            return httpx.Response(200, json={"user": {"id": 12, "name": "Bob Agent", "email": "bob@support.example"}})
        if path == "/api/v2/incremental/tickets/cursor.json":
            if "start_time" in query:
                self.start = int(query["start_time"] or 0)
            start = getattr(self, "start", 0)
            rows = [t for t in TICKETS if datetime.fromisoformat(t["updated_at"].replace("Z", "+00:00")).timestamp() >= start]
            if "cursor" not in query:
                return httpx.Response(200, json={"tickets": rows[:1], "after_cursor": "c2", "end_of_stream": False})
            return httpx.Response(200, json={"tickets": rows[1:], "end_of_stream": True})
        if path == "/api/v2/tickets/show_many.json":
            ids = query["ids"].split(",")
            return httpx.Response(200, json={"tickets": [t for t in TICKETS if str(t["id"]) in ids]})
        if path.endswith("/comments.json"):
            ticket = path.split("/")[-2]
            return httpx.Response(200, json={"comments": COMMENTS.get(ticket, []), "next_page": None})
        if path.endswith("/audits.json"):
            ticket = path.split("/")[-2]
            if ticket not in AUDITS:
                return httpx.Response(404, json={"error": "RecordNotFound"})
            return httpx.Response(200, json={"audits": AUDITS[ticket], "next_page": None})
        for name, table, key in (("users", USERS, "users"), ("organizations", ORGS, "organizations"), ("groups", GROUPS, "groups")):
            if path == f"/api/v2/{name}/show_many.json":
                ids = query["ids"].split(",")
                return httpx.Response(200, json={key: [row for rid, row in table.items() if rid in ids]})
        if path == "/api/v2/users/search.json":
            return httpx.Response(200, json={"users": [u for u in USERS.values() if (u["email"] or "").lower() == query["query"]]})
        if path == "/api/v2/organizations/search.json":
            return httpx.Response(200, json={"organizations": [o for o in ORGS.values() if o["name"].lower() == query["name"].lower()]})
        if path == "/api/v2/search/count.json":
            return httpx.Response(200, json={"count": 42, "query_seen": query["query"]})
        if path == "/api/v2/jira/links":
            if self.link_status != 200:
                return httpx.Response(self.link_status, json={"error": "Forbidden"})
            return httpx.Response(200, json={"links": LINKS, "meta": {"has_more": False}})
        if path == "/api/services/jira/links":
            return httpx.Response(404, json={"error": "nope"})
        return httpx.Response(404, json={"error": f"unexpected {path}"})


def zendesk_source(**scope) -> DataSource:
    return DataSource.model_validate(
        {
            "id": "zd",
            "type": "zendesk",
            "display_name": "Zendesk",
            "connection": {"subdomain": "acme", "email": "bob@support.example", "api_token": "t"},
            "scope": scope,
        }
    )


def split(text: str) -> list[str]:
    return [text]


class ZendeskDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.definition = load_builtin("zendesk")
        self.api = FakeZendesk()

    def adapter(self, source=None):
        return RestAdapter(self.definition, source or zendesk_source(), chunk=split, transport=httpx.MockTransport(self.api), sleep=lambda _: None)

    def bundles(self):
        adapter = self.adapter()
        return {bundle.key: bundle for bundle in adapter.to_bundles([dict(t) for t in TICKETS])}

    def test_the_definition_loads_and_has_no_comment_body(self):
        comment = self.definition.record("ZendeskComment")
        self.assertNotIn("body", [a.name for a in comment.attributes])
        self.assertEqual(self.definition.root.key_attribute, "ticket_id")

    def test_the_new_records_equal_what_the_old_zendesk_code_wrote(self):
        """fixtures/zendesk_old_mapper.json is what the Zendesk code before the
        framework wrote for these same replies (frozen before it was deleted)."""
        with open(os.path.join(os.path.dirname(__file__), "fixtures", "zendesk_old_mapper.json")) as stream:
            expected = json.load(stream)
        new = self.bundles()

        def vertices(rows):
            out = {}
            for vtype, vid, attributes in rows:
                attrs = {k: v for k, v in attributes.items() if k not in ("content_hash", "body") and v not in ("", None)}
                out.setdefault((vtype, vid), {}).update(attrs)
            return out

        for key, old in expected.items():
            bundle = new[key]
            self.assertIsNone(bundle.error)
            self.assertEqual(bundle.root_id, old["vertex_id"])
            self.assertEqual(
                vertices([(v.vertex_type, v.vertex_id, v.attributes) for v in bundle.vertices]),
                vertices(old["vertices"]),
                key,
            )
            # HAS_ATTACHMENT is new: the old code linked attachments by parent_id only.
            new_edges = sorted(
                [e.source_type, e.source_id, e.edge_type, e.target_type, e.target_id]
                for e in bundle.edges
                if e.edge_type != "HAS_ATTACHMENT"
            )
            self.assertEqual(new_edges, old["edges"], key)
            texts = {unit.owner_id: unit for unit in bundle.texts}
            ticket = texts[old["vertex_id"]]
            self.assertEqual(ticket.content_hash, old["content_hash"])
            self.assertEqual([[c.chunk_id, c.text] for c in ticket.chunks], old["ticket_chunks"])
            self.assertEqual(ticket.ctype, "zendesk_ticket")
            for comment in old["comments"]:
                unit = texts[comment["vertex_id"]]
                self.assertEqual(unit.content_hash, comment["content_hash"])
                self.assertEqual([[c.chunk_id, c.text] for c in unit.chunks], comment["chunks"])
                self.assertEqual(unit.parent, ("ZendeskTicket", old["vertex_id"]))
                self.assertEqual(unit.ctype, "zendesk_comment")
            self.assertEqual(sorted(bundle.children["ZendeskComment"]), sorted(c["vertex_id"] for c in old["comments"]))

    def test_changes_are_children_and_a_missing_audit_history_is_empty(self):
        new = self.bundles()
        self.assertEqual(
            sorted(new["1001"].children["ZendeskChange"]),
            ["zendesk:acme:change:5001:assignee", "zendesk:acme:change:5001:status"],
        )
        self.assertEqual(new["1002"].children["ZendeskChange"], [])
        self.assertTrue(new["1002"].complete)

    def test_a_comment_failure_makes_the_bundle_incomplete(self):
        original = self.api.__call__

        def failing(request):
            if str(request.url).endswith("/1001/comments.json"):
                return httpx.Response(400, json={"error": "bad"})
            return original(request)

        adapter = RestAdapter(self.definition, zendesk_source(), chunk=split, transport=httpx.MockTransport(failing), sleep=lambda _: None)
        bundles = {b.key: b for b in adapter.to_bundles([dict(TICKETS[0])])}
        self.assertFalse(bundles["1001"].complete)
        self.assertEqual(bundles["1001"].children, {})

    def test_pages_follow_the_cursor_and_start_at_the_since_time(self):
        adapter = self.adapter()
        pages = list(adapter.iter_pages({}, datetime(2026, 1, 2, 12, tzinfo=UTC), None))
        self.assertEqual([[r["id"] for r in page.records] for page in pages], [[1002], []])
        second = [q for p, q in self.api.calls if p.endswith("cursor.json")][1]
        self.assertEqual(second, {"cursor": "c2"})
        first = next(q for p, q in self.api.calls if p.endswith("cursor.json"))
        self.assertEqual(first["start_time"], str(int(datetime(2026, 1, 2, 12, tzinfo=UTC).timestamp())))

    def test_a_first_run_starts_at_the_updated_filter(self):
        adapter = self.adapter(zendesk_source(updated={"after": "2026-01-03T00:00:00+00:00"}))
        list(adapter.iter_pages({}, None, None))
        first = next(q for p, q in self.api.calls if p.endswith("cursor.json"))
        self.assertEqual(first["start_time"], str(int(datetime(2026, 1, 3, tzinfo=UTC).timestamp())))

    def test_count_query_is_built_from_the_filters(self):
        adapter = self.adapter()
        pushdown = {
            "updated": {"after": "2026-01-01T00:00:00+00:00"},
            "status": ["open", "pending"],
            "requester": {"values": ["bot@acme.com"], "mode": "exclude"},
            "organization": {"values": ["Acme Inc"], "mode": "include"},
        }
        self.assertEqual(adapter.count(pushdown), 42)
        query = next(q for p, q in self.api.calls if p.endswith("count.json"))["query"]
        self.assertEqual(
            query,
            'type:ticket updated>=2026-01-01 status:open status:pending -requester:bot@acme.com organization:"Acme Inc"',
        )

    def test_filter_values_resolve_to_ids(self):
        resolved = self.adapter().resolve({"requester": ["ann@acme.com", "nobody@x.y"], "organization": ["acme"]})
        self.assertEqual(resolved, {"requester": {"11"}, "organization": {"501"}})

    def test_connection_test_reports_the_account_and_a_link_error(self):
        self.api.link_status = 403
        result = self.adapter().test_connection()
        self.assertEqual(result["account"], {"id": 12, "name": "Bob Agent", "email": "bob@support.example"})
        self.assertIsNotNone(result["link_error"])

    def test_links_from_the_inventory(self):
        links = self.adapter().links()
        # Zendesk names the Jira issue by its key only; the Jira definition
        # turns the key into its id.
        self.assertEqual(links.target_type, "JiraIssue")
        self.assertEqual(links.source_prefix, "zendesk:acme:ticket:")
        self.assertEqual(
            links.references,
            {"zendesk:acme:ticket:1001": [{"key": "ABC-12"}], "zendesk:acme:ticket:424242": [{"key": "XYZ-1"}]},
        )
        self.assertEqual(links.skipped, 1)

    def test_a_full_sync_through_the_engine(self):
        graph = FakeGraph()
        graph.edge_type_names = {REFERENCES}
        source = zendesk_source()
        engine = SyncEngine("g", source, self.definition, self.adapter(source), graph, FakeStore(), embeddings=FakeEmbeddings())
        result = engine.run()
        self.assertEqual(result["records_written"], 2)
        self.assertEqual(graph.count("ZendeskComment"), 3)
        self.assertEqual(graph.count("ZendeskChange"), 2)
        self.assertEqual(
            sorted(t for _, t in graph.targets("ZendeskTicket", "zendesk:acme:ticket:1001", "HAS_COMMENT")),
            ["zendesk:acme:comment:1", "zendesk:acme:comment:2"],
        )
        self.assertEqual(graph.chunk_texts("ZendeskComment", "zendesk:acme:comment:2"), ["1001\nNo Mail\nChecking SSO logs"])
        self.assertEqual(
            graph.edges_from("ZendeskTicket", "zendesk:acme:ticket:1001", REFERENCES),
            [("JiraIssue", "jira:abc-12:issue", {"origin": "inventory", "via": "field"})],
        )
        self.assertEqual(
            graph.vertices["JiraIssue"]["jira:abc-12:issue"],
            {"issue_key": "ABC-12", "content_hash": "placeholder"},
        )
        self.assertNotIn("zendesk:acme:ticket:424242", graph.vertices.get("ZendeskTicket", {}))
        self.assertEqual(result["links_skipped"], 2)
        self.assertEqual(
            graph.targets("ZendeskComment", "zendesk:acme:comment:1", "HAS_ATTACHMENT"), [("Attachment", "zendesk:acme:attachment:77")]
        )
        self.assertEqual(source.sync.last_key, "1002")

    def test_a_ticket_ingested_again_keeps_its_inventory_links(self):
        graph = FakeGraph()
        graph.edge_type_names = {REFERENCES}
        source = zendesk_source()
        SyncEngine("g", source, self.definition, self.adapter(source), graph, FakeStore(), embeddings=FakeEmbeddings()).run()
        source.sync.checkpoint = None
        source.sync.last_key = None
        SyncEngine("g", source, self.definition, self.adapter(source), graph, FakeStore(), embeddings=FakeEmbeddings()).run()
        self.assertIn(
            ("JiraIssue", "jira:abc-12:issue", {"origin": "inventory", "via": "field"}),
            graph.edges_from("ZendeskTicket", "zendesk:acme:ticket:1001", REFERENCES),
        )


if __name__ == "__main__":
    unittest.main()
