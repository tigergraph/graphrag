"""Tests for connectors.framework: definitions, stored sources, filters,
the REST client, the schema and the sync engine (with a fake source and an
in-memory graph; no live calls)."""

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from connectors.framework import schema as framework_schema
from connectors.framework.adapter import Links, Page
from connectors.framework.definition import ConnectorDefinition, load_builtin
from connectors.framework.engine import SyncEngine
from connectors.framework.filters import FilterError, Filters, normalize_scope
from connectors.framework.http import ApiError, RestClient, call_error
from connectors.framework.records import (
    EdgeRecord,
    RecordBundle,
    TextUnit,
    VertexRecord,
    content_hash,
    make_chunks,
)
from connectors.framework.source import DataSource
from connectors.framework.store import MASKED_SECRET, SourceStore
from connectors.records import VertexRecord as OldVertexRecord

UTC = timezone.utc


def demo_definition(**overrides) -> ConnectorDefinition:
    data = {
        "type": "demo",
        "label": "Demo",
        "file_key": "demo_sources",
        "adapter": "demo",
        "store_secrets": True,
        "connection": [
            {"name": "site", "kind": "text", "locked": True},
            {"name": "email", "kind": "email"},
            {"name": "api_token", "kind": "secret"},
        ],
        "records": [
            {
                "name": "DemoTicket",
                "role": "root",
                "id_template": "demo:{$conn.site}:ticket:{id}",
                "key_attribute": "ticket_id",
                "has_text": True,
                "attributes": [
                    {"name": "ticket_id"},
                    {"name": "subject"},
                    {"name": "status"},
                ],
            },
            {
                "name": "DemoComment",
                "role": "child",
                "id_template": "demo:{$conn.site}:comment:{id}",
                "parent_edge": "HAS_COMMENT",
                "has_text": True,
                "attributes": [{"name": "comment_id"}, {"name": "ticket_id"}],
            },
            {
                "name": "Person",
                "role": "entity",
                "id_template": "person:{email}",
                "attributes": [{"name": "email"}, {"name": "display_name"}],
            },
        ],
        "edges": [
            {"name": "authored", "source": "DemoComment", "target": "Person"},
            {
                "name": "links_issue",
                "source": "DemoTicket",
                "target": "JiraIssue",
                "requires_type": "JiraIssue",
            },
        ],
        "checkpoint": {"field": "updated_at", "overlap_seconds": 60},
        "filters": [
            {
                "name": "status",
                "path": "status",
                "op": "in",
                "value_kind": "enum",
                "choices": ["open", "closed"],
                "pushdown": True,
            },
            {
                "name": "requester",
                "path": "requester_id",
                "op": "include_exclude",
                "value_kind": "email",
                "resolve": True,
            },
            {"name": "updated", "path": "updated_at", "op": "range", "value_kind": "date"},
            {"name": "query", "op": "query", "value_kind": "text", "pushdown": True},
        ],
        "scope_resets_checkpoint": ["status", "updated"],
    }
    data.update(overrides)
    return ConnectorDefinition.model_validate(data)


class DefinitionTests(unittest.TestCase):
    def test_a_valid_definition_loads(self):
        definition = demo_definition()
        self.assertEqual(definition.root.name, "DemoTicket")
        self.assertEqual([child.name for child in definition.children()], ["DemoComment"])
        self.assertEqual(definition.secret_fields(), ["api_token"])
        self.assertEqual(definition.locked_fields(), ["site"])
        self.assertEqual(definition.vertex_id("DemoTicket", {"id": "7"}, conn={"site": "acme"}), "demo:acme:ticket:7")
        self.assertEqual(definition.record("DemoComment").ctype, "democomment")

    def test_a_comment_with_text_cannot_keep_a_body_attribute(self):
        records = demo_definition().model_dump()["records"]
        records[1]["attributes"].append({"name": "body"})
        with self.assertRaisesRegex(ValueError, "stored only in chunks"):
            demo_definition(records=records)

    def test_the_framework_owns_content_hash(self):
        records = demo_definition().model_dump()["records"]
        records[0]["attributes"].append({"name": "content_hash"})
        with self.assertRaisesRegex(ValueError, "added by the framework"):
            demo_definition(records=records)

    def test_one_root_with_text_and_a_key(self):
        records = demo_definition().model_dump()["records"]
        records[2]["role"] = "root"
        with self.assertRaisesRegex(ValueError, "root"):
            demo_definition(records=records)

    def test_an_edge_to_an_unknown_type_needs_requires_type(self):
        with self.assertRaisesRegex(ValueError, "requires_type"):
            demo_definition(edges=[{"name": "x", "source": "DemoTicket", "target": "Other"}])

    def test_a_query_filter_must_be_pushed_down(self):
        with self.assertRaisesRegex(ValueError, "pushed down"):
            demo_definition(filters=[{"name": "q", "op": "query"}])

    def test_unknown_builtin(self):
        with self.assertRaises(KeyError):
            load_builtin("no_such_connector")
        with self.assertRaises(KeyError):
            load_builtin("../etc")

    def test_old_records_path_still_works(self):
        self.assertIs(OldVertexRecord, VertexRecord)


class RecordHelperTests(unittest.TestCase):
    def test_chunk_ids_carry_the_owner_index_and_digest(self):
        chunks = make_chunks("demo:t:1", ["first", "  ", "second"])
        self.assertEqual([chunk.index for chunk in chunks], [0, 2])
        self.assertTrue(chunks[0].chunk_id.startswith("demo:t:1:chunk:0:"))
        self.assertNotEqual(make_chunks("o", ["a"])[0].chunk_id, make_chunks("o", ["b"])[0].chunk_id)

    def test_content_hash_ignores_key_order(self):
        self.assertEqual(content_hash({"a": 1, "b": 2}), content_hash({"b": 2, "a": 1}))


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.definition = demo_definition()

    def test_scope_values_are_checked_and_cleaned(self):
        scope = normalize_scope(
            self.definition,
            {
                "status": ["open", "open"],
                "requester": {"values": [" Bot@Example.com "], "mode": "exclude"},
                "updated": {"after": "2026-01-01"},
                "query": "  priority = High ",
            },
        )
        self.assertEqual(scope["status"], ["open"])
        self.assertEqual(scope["requester"], {"values": ["bot@example.com"], "mode": "exclude"})
        self.assertEqual(scope["updated"], {"after": "2026-01-01T00:00:00+00:00"})
        self.assertEqual(scope["query"], "priority = High")

    def test_bad_values_are_refused(self):
        for scope in (
            {"status": ["pending"]},
            {"requester": {"values": ["not-an-email"], "mode": "exclude"}},
            {"requester": {"values": ["a@b.c"], "mode": "maybe"}},
            {"updated": {"after": "2026-02-01", "before": "2026-01-01"}},
            {"nope": ["x"]},
        ):
            with self.assertRaises(FilterError, msg=scope):
                normalize_scope(self.definition, scope)

    def test_records_are_matched(self):
        filters = Filters(
            self.definition,
            {
                "status": ["open"],
                "requester": {"values": ["bot@example.com"], "mode": "exclude"},
                "updated": {"after": "2026-01-01"},
                "query": "anything",
            },
            resolved={"requester": {"42"}},
        )
        keep = {"status": "Open", "requester_id": 7, "updated_at": "2026-03-01T00:00:00Z"}
        self.assertTrue(filters.matches(keep))
        self.assertFalse(filters.matches({**keep, "status": "closed"}))
        self.assertFalse(filters.matches({**keep, "requester_id": 42}))
        self.assertFalse(filters.matches({**keep, "updated_at": "2025-12-31T00:00:00Z"}))
        self.assertFalse(filters.matches({**keep, "updated_at": None}))
        self.assertEqual(filters.pushdown(), {"status": ["open"], "query": "anything"})
        self.assertEqual(filters.to_resolve(), {"requester": ["bot@example.com"]})

    def test_an_include_filter_whose_values_matched_nothing_keeps_nothing(self):
        filters = Filters(self.definition, {"requester": {"values": ["x@y.z"], "mode": "include"}}, resolved={})
        self.assertFalse(filters.matches({"requester_id": 1}))
        filters = Filters(self.definition, {"requester": {"values": ["x@y.z"], "mode": "exclude"}}, resolved={})
        self.assertTrue(filters.matches({"requester_id": 1}))

    def test_list_values_match_any_item(self):
        definition = demo_definition(
            filters=[{"name": "tag", "path": "tags", "op": "in", "value_kind": "string"}],
            scope_resets_checkpoint="all",
        )
        filters = Filters(definition, {"tag": ["urgent"]})
        self.assertTrue(filters.matches({"tags": ["a", "URGENT"]}))
        self.assertFalse(filters.matches({"tags": []}))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.store = SourceStore(demo_definition(), config_root=self.root)
        os.makedirs(os.path.join(self.root, "g"))
        with open(os.path.join(self.root, "g", "data_sources.json"), "w") as stream:
            json.dump({"sources": [{"id": "jira1"}], "zendesk_sources": []}, stream)

    def tearDown(self):
        shutil.rmtree(self.root)

    def source(self, **changes) -> DataSource:
        data = {
            "id": "d1",
            "type": "demo",
            "display_name": " Demo ",
            "connection": {"site": "acme", "email": "a@acme.com", "api_token": "secret"},
            "scope": {"status": ["open"]},
        }
        data.update(changes)
        return DataSource.model_validate(data)

    def document(self) -> dict:
        with open(os.path.join(self.root, "g", "data_sources.json")) as stream:
            return json.load(stream)

    def test_save_keeps_the_other_connectors_keys(self):
        self.store.upsert("g", self.source())
        document = self.document()
        self.assertEqual(document["sources"], [{"id": "jira1"}])
        self.assertEqual(document["demo_sources"][0]["display_name"], "Demo")
        self.assertEqual(document["demo_sources"][0]["connection"]["api_token"], "secret")

    def test_ids_are_unique_across_connectors(self):
        with self.assertRaisesRegex(ValueError, "already used"):
            self.store.upsert("g", self.source(id="jira1"))

    def test_list_redacts_secrets_and_an_empty_secret_keeps_the_stored_one(self):
        self.store.upsert("g", self.source())
        self.assertEqual(self.store.list("g")[0]["connection"]["api_token"], "")
        self.store.upsert("g", self.source(connection={"site": "acme", "email": "a@acme.com", "api_token": MASKED_SECRET}))
        self.assertEqual(self.store.get("g", "d1").connection["api_token"], "secret")

    def test_secrets_are_not_saved_when_the_definition_says_so(self):
        store = SourceStore(demo_definition(store_secrets=False), config_root=self.root)
        store.upsert("g", self.source())
        self.assertNotIn("api_token", self.document()["demo_sources"][0]["connection"])

    def test_a_locked_field_changes_only_on_an_unused_draft(self):
        self.store.upsert("g", self.source())
        self.store.upsert("g", self.source(connection={"site": "other", "email": "a@acme.com"}))
        used = self.store.get("g", "d1")
        used.sync.checkpoint = datetime(2026, 1, 1, tzinfo=UTC)
        self.store.update_runtime_state("g", used)
        with self.assertRaisesRegex(ValueError, "cannot be changed"):
            self.store.upsert("g", self.source(connection={"site": "third", "email": "a@acme.com"}))

    def test_a_reset_filter_change_starts_over_and_others_do_not(self):
        self.store.upsert("g", self.source())
        stored = self.store.get("g", "d1")
        stored.sync.checkpoint = datetime(2026, 1, 1, tzinfo=UTC)
        stored.sync.failed_ids = ["9"]
        stored.sync.last_tested_at = datetime(2026, 1, 1, tzinfo=UTC)
        self.store.update_runtime_state("g", stored)
        self.store.upsert("g", self.source(scope={"status": ["open"], "requester": {"values": ["x@y.z"], "mode": "exclude"}}))
        kept = self.store.get("g", "d1").sync
        self.assertIsNotNone(kept.checkpoint)
        self.assertEqual(kept.failed_ids, ["9"])
        self.store.upsert("g", self.source(scope={"status": ["closed"]}))
        reset = self.store.get("g", "d1").sync
        self.assertIsNone(reset.checkpoint)
        self.assertEqual(reset.failed_ids, [])

    def test_a_changed_connection_needs_a_new_test(self):
        self.store.upsert("g", self.source())
        stored = self.store.get("g", "d1")
        stored.sync.last_tested_at = datetime(2026, 1, 1, tzinfo=UTC)
        self.store.update_runtime_state("g", stored)
        self.store.upsert("g", self.source(connection={"site": "acme", "email": "b@acme.com"}))
        self.assertIsNone(self.store.get("g", "d1").sync.last_tested_at)

    def test_connection_fields_are_checked(self):
        for connection in (
            {"site": "acme", "email": "nope"},
            {"site": "", "email": "a@acme.com"},
            {"site": "acme", "email": "a@acme.com", "extra": "x"},
        ):
            with self.assertRaises(ValueError, msg=connection):
                self.store.upsert("g", self.source(connection=connection))

    def test_a_new_source_takes_the_definitions_overlap_unless_the_form_sets_one(self):
        self.store.upsert("g", self.source())
        self.assertEqual(self.store.get("g", "d1").sync.overlap_seconds, 60)
        self.store.upsert("g", self.source(sync={"overlap_seconds": 300}))
        self.assertEqual(self.store.get("g", "d1").sync.overlap_seconds, 300)
        self.store.upsert("g", self.source())
        self.assertEqual(self.store.get("g", "d1").sync.overlap_seconds, 300)

    def test_delete(self):
        self.store.upsert("g", self.source())
        self.store.delete("g", "d1")
        self.assertEqual(self.store.list("g"), [])
        with self.assertRaises(KeyError):
            self.store.delete("g", "d1")


class RestClientTests(unittest.TestCase):
    def client(self, handler, **kwargs):
        self.waits = []
        return RestClient(
            "https://api.example.com",
            label="Demo",
            transport=httpx.MockTransport(handler),
            sleep=self.waits.append,
            **kwargs,
        )

    def test_auth_headers(self):
        seen = {}

        def handler(request):
            seen.update(request.headers)
            return httpx.Response(200, json={})

        self.client(handler, auth="basic_email_token", username="a@b.c", secret="t").get("/x")
        self.assertTrue(seen["authorization"].startswith("Basic "))
        self.client(handler, auth="bearer", secret="t").get("/x")
        self.assertEqual(seen["authorization"], "Bearer t")
        self.client(handler, auth="api_key_header", secret="t", header="X-Api-Key").get("/x")
        self.assertEqual(seen["x-api-key"], "t")

    def test_429_waits_for_retry_after_then_succeeds(self):
        replies = [httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200, json={"ok": True})]
        client = self.client(lambda request: replies.pop(0))
        self.assertEqual(client.get("/x"), {"ok": True})
        self.assertEqual(self.waits, [3.0])

    def test_errors_carry_the_status_and_message(self):
        client = self.client(lambda request: httpx.Response(404, json={"errorMessages": ["No issue"]}))
        with self.assertRaises(ApiError) as caught:
            client.get("/issue/1?expand=x")
        self.assertEqual(caught.exception.status_code, 404)
        self.assertIn("No issue", caught.exception.message)
        self.assertEqual(call_error(caught.exception, "Demo").detail, "Demo was not found at this address.")
        self.assertEqual(call_error(caught.exception, "Demo", {404: "Use the site name."}).detail, "Use the site name.")

    def test_server_errors_are_retried_then_reported(self):
        client = self.client(lambda request: httpx.Response(503, json={"message": "busy"}), max_attempts=3)
        with self.assertRaises(ApiError) as caught:
            client.get("/x")
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(len(self.waits), 2)


class SchemaTests(unittest.TestCase):
    def test_proposal_adds_comment_chunk_and_link_edges(self):
        proposal = framework_schema.proposal(demo_definition(), {"JiraIssue"})
        edges = {edge.name: edge.pairs for edge in proposal.edges}
        self.assertEqual(edges["HAS_COMMENT"], [("DemoTicket", "DemoComment")])
        self.assertEqual(
            sorted(edges["HAS_CHUNK"]),
            [("DemoComment", "DocumentChunk"), ("DemoTicket", "DocumentChunk")],
        )
        self.assertEqual(edges["links_issue"], [("DemoTicket", "JiraIssue")])
        comment = next(vertex for vertex in proposal.vertices if vertex.name == "DemoComment")
        names = [attribute.name for attribute in comment.attributes]
        self.assertIn("content_hash", names)
        self.assertNotIn("body", names)
        person = next(vertex for vertex in proposal.vertices if vertex.name == "Person")
        self.assertNotIn("content_hash", [attribute.name for attribute in person.attributes])

    def test_a_link_edge_waits_for_its_target_type(self):
        proposal = framework_schema.proposal(demo_definition(), set())
        self.assertNotIn("links_issue", [edge.name for edge in proposal.edges])

    def test_contains_pairs_cover_records_with_text(self):
        pairs = framework_schema.contains_pairs(demo_definition())
        self.assertEqual(
            sorted(pairs),
            [
                ("CONTAINS_ENTITY", "Document", "DemoComment"),
                ("CONTAINS_ENTITY", "Document", "DemoTicket"),
                ("CONTAINS_ENTITY", "DocumentChunk", "DemoComment"),
                ("CONTAINS_ENTITY", "DocumentChunk", "DemoTicket"),
            ],
        )


# ---------------------------------------------------------------------------
# Sync engine
# ---------------------------------------------------------------------------


class FakeGraph:
    """An in-memory graph with the GraphIO calls the engine makes."""

    def __init__(self):
        self.vertices: dict[str, dict[str, dict]] = {}
        self.edges: set[tuple[str, str, str, str, str]] = set()
        self.edge_attributes: dict[tuple[str, str, str, str, str], dict] = {}
        self.fail_upsert_of: set[str] = set()
        self.edge_type_names: set[str] = set()

    def edge_types(self):
        return set(self.edge_type_names)

    def existing(self, vertex_type, vertex_ids):
        stored = self.vertices.get(vertex_type, {})
        return {vid for vid in vertex_ids if vid in stored}

    def sources_with_edge(self, vertex_type, edge_type, prefix):
        return {e[1] for e in self.edges if e[0] == vertex_type and e[2] == edge_type and e[1].startswith(prefix)}

    def delete_edges(self, vertex_type, vertex_id, edge_type):
        self.edges = {e for e in self.edges if not (e[0] == vertex_type and e[1] == vertex_id and e[2] == edge_type)}

    def delete_edge(self, source_type, source_id, edge_type, target_type, target_id):
        self.edges.discard((source_type, source_id, edge_type, target_type, target_id))

    def edges_from(self, vertex_type, vertex_id, edge_type):
        return [
            (e[3], e[4], dict(self.edge_attributes.get(e, {})))
            for e in self.edges
            if e[0] == vertex_type and e[1] == vertex_id and e[2] == edge_type
        ]

    def attribute_values(self, vertex_type, attribute, require=None):
        return {
            str(attributes.get(attribute))
            for attributes in self.vertices.get(vertex_type, {}).values()
            if attributes.get(attribute) and (not require or attributes.get(require))
        }

    def stored_hashes(self, vertex_type, vertex_ids):
        stored = self.vertices.get(vertex_type, {})
        return {vid: str(stored[vid].get("content_hash", "")) for vid in vertex_ids if vid in stored}

    def keys_without_hash(self, vertex_type, key_attribute):
        return [
            str(attributes.get(key_attribute))
            for attributes in self.vertices.get(vertex_type, {}).values()
            if not attributes.get("content_hash")
        ]

    def targets(self, vertex_type, vertex_id, edge_type):
        return [(e[3], e[4]) for e in self.edges if e[0] == vertex_type and e[1] == vertex_id and e[2] == edge_type]

    def upsert(self, vertices, edges):
        for vertex in vertices:
            if vertex.vertex_id in self.fail_upsert_of:
                raise RuntimeError(f"rejected {vertex.vertex_id}")
            stored = self.vertices.setdefault(vertex.vertex_type, {}).setdefault(vertex.vertex_id, {})
            stored.update(vertex.attributes)
        for edge in edges:
            for vertex_type, vertex_id in ((edge.source_type, edge.source_id), (edge.target_type, edge.target_id)):
                self.vertices.setdefault(vertex_type, {}).setdefault(vertex_id, {})
            key = (edge.source_type, edge.source_id, edge.edge_type, edge.target_type, edge.target_id)
            self.edges.add(key)
            if edge.attributes:
                self.edge_attributes[key] = dict(edge.attributes)

    def delete(self, vertex_type, vertex_ids):
        for vertex_id in vertex_ids:
            self.vertices.get(vertex_type, {}).pop(vertex_id, None)
            self.edges = {
                e for e in self.edges if not ((e[0], e[1]) == (vertex_type, vertex_id) or (e[3], e[4]) == (vertex_type, vertex_id))
            }

    def set_attributes(self, vertex_type, vertex_id, attributes):
        self.vertices.setdefault(vertex_type, {}).setdefault(vertex_id, {}).update(attributes)

    # helpers for assertions
    def chunk_texts(self, owner_type, owner_id):
        ids = [tid for ttype, tid in self.targets(owner_type, owner_id, "HAS_CHUNK") if ttype == "DocumentChunk"]
        return sorted(self.vertices["Content"][cid]["text"] for cid in ids)

    def count(self, vertex_type):
        return len(self.vertices.get(vertex_type, {}))


class FakeEmbeddings:
    def __init__(self):
        self.added: list[str] = []
        self.removed: list[str] = []
        self.fail = False

    async def aadd_embeddings(self, texts, metadatas):
        if self.fail:
            raise RuntimeError("embedding service down")
        self.added.extend(metadata["vertex_id"][0] for metadata in metadatas)

    def remove_embeddings(self, ids=None):
        self.removed.extend(ids or [])


class FakeStore:
    def __init__(self):
        self.saves = 0

    def update_runtime_state(self, graphname, source):
        self.saves += 1


def test_a_connection_field_removed_from_the_definition_is_dropped_on_load(tmp_path):
    from connectors.framework.store import SourceStore

    definition = load_builtin("zendesk")
    folder = tmp_path / "G"
    folder.mkdir()
    (folder / "data_sources.json").write_text(json.dumps({definition.file_key: [{
        "id": "z", "type": "zendesk", "display_name": "Z",
        "connection": {"subdomain": "acme", "email": "a@acme.com", "removed_field": "x"},
    }]}))
    store = SourceStore(definition, str(tmp_path))
    source = store.get("G", "z")
    assert "removed_field" not in source.connection
    # The UI sends the loaded connection back: it saves.
    store.upsert("G", source)
    assert "removed_field" not in json.loads((folder / "data_sources.json").read_text())[definition.file_key][0]["connection"]


class ConfigStore(FakeStore):
    """A store with a config folder holding the graph's data_sources.json,
    so references see the other connectors configured on graph ``g``."""

    def __init__(self, root, documents=None):
        super().__init__()
        self.config_root = root
        folder = os.path.join(root, "g")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "data_sources.json"), "w", encoding="utf-8") as stream:
            json.dump(documents or {}, stream)


class FakeAdapter:
    """A source holding tickets with comments, in memory."""

    def __init__(self, definition, tickets):
        self.definition = definition
        self.tickets = tickets  # key -> ticket dict
        self.fail_comments_for: set[str] = set()
        self.since_seen = []
        self.pushdown_seen = []
        self.resolve_seen = []
        self.closed = False

    def resolve(self, values):
        self.resolve_seen.append(values)
        return {"requester": {"42"}} if "requester" in values else {}

    def iter_pages(self, pushdown, since, state):
        self.since_seen.append(since)
        self.pushdown_seen.append(pushdown)
        rows = sorted(self.tickets.values(), key=lambda t: t["updated_at"])
        if since is not None:
            rows = [t for t in rows if datetime.fromisoformat(t["updated_at"]) >= since]
        for start in range(0, len(rows), 2):
            yield Page([dict(t) for t in rows[start : start + 2]])

    def fetch(self, keys):
        return [dict(self.tickets[key]) for key in keys if key in self.tickets]

    def record_key(self, record):
        return str(record["id"])

    def record_updated(self, record):
        return datetime.fromisoformat(record["updated_at"])

    def to_bundles(self, records):
        bundles = []
        for ticket in records:
            key = str(ticket["id"])
            root_id = f"demo:acme:ticket:{key}"
            ticket_text = f"{ticket['subject']}\n{ticket['description']}"
            vertices = [VertexRecord("DemoTicket", root_id, {"ticket_id": key, "subject": ticket["subject"], "status": ticket["status"]})]
            edges = []
            texts = [
                TextUnit(
                    "DemoTicket",
                    root_id,
                    "demo_ticket",
                    content_hash({"subject": ticket["subject"], "description": ticket["description"], "status": ticket["status"]}),
                    make_chunks(root_id, [ticket_text]),
                )
            ]
            complete = key not in self.fail_comments_for
            comments = [] if not complete else ticket["comments"]
            comment_ids = []
            for comment in comments:
                cid = f"demo:acme:comment:{comment['id']}"
                comment_ids.append(cid)
                vertices.append(VertexRecord("DemoComment", cid, {"comment_id": comment["id"], "ticket_id": key}))
                person = f"person:{comment['author']}"
                vertices.append(VertexRecord("Person", person, {"email": comment["author"]}))
                edges.append(EdgeRecord("DemoComment", cid, "authored", "Person", person))
                texts.append(
                    TextUnit(
                        "DemoComment",
                        cid,
                        "demo_comment",
                        content_hash({"body": comment["body"]}),
                        make_chunks(cid, [comment["body"]]),
                        parent=("DemoTicket", root_id),
                    )
                )
            bundles.append(
                RecordBundle(
                    key=key,
                    root_type="DemoTicket",
                    root_id=root_id,
                    vertices=vertices,
                    edges=edges,
                    texts=texts,
                    children={"DemoComment": comment_ids} if complete else {},
                    updated=datetime.fromisoformat(ticket["updated_at"]),
                    complete=complete,
                )
            )
        return bundles

    def links(self):
        return Links()

    def close(self):
        self.closed = True


def ticket(key, *, status="open", updated="2026-01-01T10:00:00+00:00", requester="7", comments=None):
    return {
        "id": key,
        "status": status,
        "subject": f"Ticket {key}",
        "description": f"Description of {key}",
        "requester_id": requester,
        "updated_at": updated,
        "comments": comments if comments is not None else [
            {"id": f"{key}01", "body": f"First comment on {key}", "author": "ann@acme.com"},
        ],
    }


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.definition = demo_definition()
        self.graph = FakeGraph()
        self.embeddings = FakeEmbeddings()
        self.store = FakeStore()
        self.tickets = {
            "1": ticket("1"),
            "2": ticket(
                "2",
                updated="2026-01-02T10:00:00+00:00",
                comments=[
                    {"id": "201", "body": "Customer reports a crash", "author": "ann@acme.com"},
                    {"id": "202", "body": "Fixed in build 7", "author": "bob@acme.com"},
                ],
            ),
        }
        self.source = DataSource.model_validate(
            {"id": "d1", "type": "demo", "display_name": "Demo", "connection": {"site": "acme"}}
        )

    def run_sync(self, adapter=None, **kwargs):
        self.adapter = adapter or FakeAdapter(self.definition, self.tickets)
        engine = SyncEngine(
            "g",
            self.source,
            self.definition,
            self.adapter,
            self.graph,
            self.store,
            embeddings=self.embeddings,
            **kwargs,
        )
        return engine.run()

    def test_first_run_writes_records_comments_and_chunks_once(self):
        result = self.run_sync()
        self.assertEqual(result["records_written"], 2)
        self.assertEqual(self.graph.count("DemoTicket"), 2)
        self.assertEqual(self.graph.count("DemoComment"), 3)
        self.assertEqual(self.graph.count("DocumentChunk"), 5)
        self.assertEqual(self.graph.chunk_texts("DemoComment", "demo:acme:comment:201"), ["Customer reports a crash"])
        # The comment vertex has no copy of its text.
        self.assertNotIn("body", self.graph.vertices["DemoComment"]["demo:acme:comment:201"])
        # Ticket -> comments is an edge a structured query can walk.
        self.assertEqual(
            sorted(self.graph.targets("DemoTicket", "demo:acme:ticket:2", "HAS_COMMENT")),
            [("DemoComment", "demo:acme:comment:201"), ("DemoComment", "demo:acme:comment:202")],
        )
        # A comment chunk links to the comment and to its ticket.
        chunk = next(tid for _, tid in self.graph.targets("DemoComment", "demo:acme:comment:201", "HAS_CHUNK"))
        self.assertIn(("DemoTicket", "demo:acme:ticket:2"), self.graph.targets("DocumentChunk", chunk, "CONTAINS_ENTITY"))
        self.assertEqual(len(self.embeddings.added), 5)
        self.assertTrue(all(self.graph.vertices["DocumentChunk"][c]["epoch_processed"] for c in self.embeddings.added))
        self.assertTrue(all(v.get("content_hash") for v in self.graph.vertices["DemoComment"].values()))
        self.assertEqual(self.source.sync.checkpoint, datetime(2026, 1, 2, 10, tzinfo=UTC))
        self.assertTrue(result["rebuild_required"])
        self.assertTrue(self.adapter.closed)

    def test_an_unchanged_second_run_writes_no_text(self):
        self.run_sync()
        self.embeddings.added.clear()
        result = self.run_sync()
        self.assertEqual(result["records_written"], 0)
        # Only ticket 2 is inside checkpoint - overlap; it is unchanged.
        self.assertEqual(result["records_unchanged"], 1)
        self.assertEqual(self.embeddings.added, [])
        self.assertFalse(result["rebuild_required"])
        # The source was made without the store, so it has the 120 s default.
        self.assertEqual(self.adapter.since_seen[-1], datetime(2026, 1, 2, 9, 58, tzinfo=UTC))

    def test_a_ticket_change_keeps_its_comments_chunks(self):
        self.run_sync()
        before = self.graph.chunk_texts("DemoComment", "demo:acme:comment:201")
        self.tickets["2"]["status"] = "closed"
        self.embeddings.added.clear()
        self.run_sync()
        self.assertEqual(self.graph.chunk_texts("DemoComment", "demo:acme:comment:201"), before)
        self.assertEqual(self.graph.count("DocumentChunk"), 5)
        # Only the ticket's own text was embedded again.
        self.assertEqual(len(self.embeddings.added), 1)
        self.assertTrue(self.embeddings.added[0].startswith("demo:acme:ticket:2:chunk:"))

    def test_a_changed_comment_replaces_only_its_own_chunks(self):
        self.run_sync()
        old = [tid for _, tid in self.graph.targets("DemoComment", "demo:acme:comment:202", "HAS_CHUNK")]
        self.tickets["2"]["comments"][1]["body"] = "Fixed in build 8"
        self.embeddings.added.clear()
        self.run_sync()
        self.assertEqual(self.graph.chunk_texts("DemoComment", "demo:acme:comment:202"), ["Fixed in build 8"])
        self.assertEqual(self.graph.chunk_texts("DemoComment", "demo:acme:comment:201"), ["Customer reports a crash"])
        self.assertEqual(self.embeddings.removed, old)
        self.assertNotIn(old[0], self.graph.vertices["DocumentChunk"])
        self.assertNotIn(old[0], self.graph.vertices["Content"])
        self.assertEqual(len(self.embeddings.added), 1)

    def test_a_comment_deleted_upstream_is_removed_with_its_chunks(self):
        self.run_sync()
        self.tickets["2"]["comments"].pop(0)
        result = self.run_sync()
        self.assertEqual(result["children_deleted"], 1)
        self.assertNotIn("demo:acme:comment:201", self.graph.vertices["DemoComment"])
        self.assertEqual(self.graph.count("DocumentChunk"), 4)
        self.assertTrue(result["rebuild_required"])

    def test_a_new_comment_embeds_only_that_comment(self):
        self.run_sync()
        self.tickets["1"]["comments"].append({"id": "102", "body": "Second comment", "author": "ann@acme.com"})
        # A new comment moves the ticket's updated time at the source.
        self.tickets["1"]["updated_at"] = "2026-01-05T10:00:00+00:00"
        self.embeddings.added.clear()
        self.run_sync()
        self.assertEqual(len(self.embeddings.added), 1)
        self.assertTrue(self.embeddings.added[0].startswith("demo:acme:comment:102:chunk:"))

    def test_filters_apply_in_the_main_pass_and_on_retries(self):
        self.tickets["3"] = ticket("3", requester="42", updated="2026-01-03T10:00:00+00:00")
        self.source.scope = {"requester": {"values": ["bot@acme.com"], "mode": "exclude"}}
        self.source.sync.failed_ids = ["3"]
        result = self.run_sync()
        self.assertNotIn("demo:acme:ticket:3", self.graph.vertices["DemoTicket"])
        self.assertEqual(self.source.sync.failed_ids, [])
        self.assertEqual(result["records_filtered"], 2)  # once on retry, once in the pass
        self.assertEqual(self.adapter.resolve_seen, [{"requester": ["bot@acme.com"]}])

    def test_pushdown_reaches_the_adapter(self):
        self.source.scope = {"status": ["open"], "query": "x = 1"}
        self.run_sync()
        self.assertEqual(self.adapter.pushdown_seen, [{"status": ["open"], "query": "x = 1"}])

    def test_a_failed_write_is_retried_next_run(self):
        self.graph.fail_upsert_of = {"demo:acme:ticket:1"}
        result = self.run_sync()
        self.assertEqual(result["failed_ids"], ["1"])
        self.assertEqual(self.source.sync.last_error, "some records failed")
        self.graph.fail_upsert_of = set()
        result = self.run_sync()
        self.assertEqual(result["failed_ids"], [])
        self.assertIn("demo:acme:ticket:1", self.graph.vertices["DemoTicket"])
        self.assertIsNone(self.source.sync.last_error)

    def test_the_hash_is_written_only_after_embedding(self):
        self.embeddings.fail = True
        result = self.run_sync()
        self.assertEqual(sorted(result["failed_ids"]), ["1", "2"])
        self.assertTrue(all(not v.get("content_hash") for v in self.graph.vertices["DemoTicket"].values()))
        # Next run: the records come back through the failed list and the
        # unfinished (empty hash) check, and are written once.
        self.embeddings.fail = False
        self.source.sync.failed_ids = []
        result = self.run_sync()
        self.assertEqual(result["records_written"], 2)
        self.assertTrue(all(v.get("content_hash") for v in self.graph.vertices["DemoTicket"].values()))
        self.assertEqual(self.graph.count("DocumentChunk"), 5)

    def test_children_not_fetched_are_kept_and_fetched_again(self):
        self.run_sync()
        adapter = FakeAdapter(self.definition, self.tickets)
        adapter.fail_comments_for = {"2"}
        self.source.sync.checkpoint = None
        result = self.run_sync(adapter)
        self.assertEqual(result["pending_ids"], ["2"])
        self.assertEqual(self.graph.count("DemoComment"), 3)  # nothing deleted
        result = self.run_sync()
        self.assertEqual(result["pending_ids"], [])

    def test_a_record_gone_from_the_source_stops_being_retried(self):
        self.source.sync.failed_ids = ["99"]
        result = self.run_sync()
        self.assertEqual(result["failed_ids"], [])

    def test_refusals(self):
        self.source.enabled = False
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.run_sync()
        self.source.enabled = True
        with self.assertRaisesRegex(RuntimeError, "schema is not installed"):
            self.run_sync(schema_status=lambda: {"status": "not_installed"})
        self.assertIn("not installed", self.source.sync.last_error)
        definition = demo_definition(
            filters=[{"name": "status", "path": "status", "op": "in", "required": True}],
            scope_resets_checkpoint="all",
        )
        self.definition = definition
        with self.assertRaisesRegex(ValueError, "Set the status filter"):
            self.run_sync()


if __name__ == "__main__":
    unittest.main()
