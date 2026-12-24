"""Confluence as metadata only: connectors/definitions/confluence.json read by
the generic REST adapter and sync engine, against recorded-style Confluence
Cloud replies (confluence_fake.py)."""

import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timezone

import httpx

from connectors.framework.definition import load_builtin
from connectors.framework.engine import SyncEngine
from connectors.framework.expr import Scope, render
from connectors.framework.references import REFERENCES
from connectors.framework.rest_adapter import RestAdapter
from connectors.framework.source import DataSource

import confluence_fake
from confluence_fake import SEARCH, SITE, FakeConfluence
from test_connector_framework import ConfigStore, FakeEmbeddings, FakeGraph, FakeStore

# Jira and Zendesk configured on the same graph: Jira project ABC and the
# Zendesk subdomain acme are known, so their keys and URLs are recognized.
OTHERS = {
    "jira_sources": [{"id": "j", "type": "jira", "connection": {"site": "acme.atlassian.net"}, "scope": {"project": ["ABC"]}}],
    "zendesk_sources": [{"id": "z", "type": "zendesk", "connection": {"subdomain": "acme"}}],
}

UTC = timezone.utc
PAGE = f"confluence:{SITE}:page:101"
BLOG = f"confluence:{SITE}:blogpost:202"


def confluence_source(**scope) -> DataSource:
    return DataSource.model_validate(
        {
            "id": "cf",
            "type": "confluence",
            "display_name": "Confluence",
            "connection": {"site": SITE, "email": "me@acme.com", "api_token": "t"},
            "scope": scope,
        }
    )


def split(text: str) -> list[str]:
    return [text]


def result_waiting(root):
    with open(os.path.join(root, "g", "references.json"), encoding="utf-8") as stream:
        return json.load(stream)["waiting"]


class GraphWithValues(FakeGraph):
    def attribute_values(self, vertex_type, attribute, require=None):
        return {
            str(attributes.get(attribute))
            for attributes in self.vertices.get(vertex_type, {}).values()
            if attributes.get(attribute) and (not require or attributes.get(require))
        }


class ConfluenceDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.definition = load_builtin("confluence")
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.api = FakeConfluence()

    def adapter(self, source=None):
        return RestAdapter(
            self.definition,
            source or confluence_source(),
            chunk=split,
            transport=httpx.MockTransport(self.api),
            sleep=lambda _: None,
        )

    def bundles(self, adapter=None):
        adapter = adapter or self.adapter()
        return {bundle.key: bundle for bundle in adapter.to_bundles([dict(row) for row in SEARCH])}

    def engine(self, graph, source=None, others=OTHERS, **kwargs):
        source = source or confluence_source()
        store = ConfigStore(self.root, others)
        return SyncEngine("g", source, self.definition, self.adapter(source), graph, store, embeddings=FakeEmbeddings(), **kwargs)

    @staticmethod
    def references(graph, vertex_id=PAGE):
        return sorted(
            (target_type, target_id, attributes.get("via"))
            for target_type, target_id, attributes in graph.edges_from("ConfluencePage", vertex_id, REFERENCES)
        )

    # -- the definition ----------------------------------------------------

    def test_the_definition_loads_and_comments_keep_no_body(self):
        comment = self.definition.record("ConfluenceComment")
        self.assertNotIn("body", [a.name for a in comment.attributes])
        self.assertEqual(comment.parent_edge, "HAS_COMMENT")
        self.assertEqual(self.definition.root.key_attribute, "page_id")
        self.assertFalse(self.definition.store_secrets)

    def test_the_site_is_cleaned_to_a_host(self):
        site = next(f for f in self.definition.connection if f.name == "site")
        self.assertEqual(site.clean("https://Acme.atlassian.net/wiki/"), "acme.atlassian.net")
        self.assertEqual(site.clean("acme.atlassian.net"), "acme.atlassian.net")
        with self.assertRaises(ValueError):
            site.clean("https://acme.atlassian.net/wiki/spaces/ENG")

    # -- records -----------------------------------------------------------

    def test_the_new_records_equal_what_the_old_confluence_code_wrote(self):
        """fixtures/confluence_old_mapper.json is what the Confluence mapper
        before the framework wrote for these same replies."""
        with open(os.path.join(os.path.dirname(__file__), "fixtures", "confluence_old_mapper.json")) as stream:
            expected = json.load(stream)
        new = self.bundles()

        def vertices(rows):
            out = {}
            for vtype, vid, attributes in rows:
                attrs = {k: v for k, v in attributes.items() if k not in ("content_hash", "body") and v not in ("", None)}
                out.setdefault((vtype, vid), {}).update(attrs)
            return out

        # The old mapper left links to Jira and Zendesk to its sync step;
        # they are checked in the engine tests below.
        own = set(self.definition.vertex_types())
        for key, old in expected.items():
            bundle = new[key]
            self.assertIsNone(bundle.error)
            self.assertEqual(bundle.root_id, old["vertex_id"])
            self.assertEqual(
                vertices([(v.vertex_type, v.vertex_id, v.attributes) for v in bundle.vertices if v.vertex_type in own]),
                vertices(old["vertices"]),
                key,
            )
            new_edges = sorted(
                [e.source_type, e.source_id, e.edge_type, e.target_type, e.target_id]
                for e in bundle.edges
                # HAS_ATTACHMENT is new: the old code linked attachments by parent_id only.
                if e.target_type in own and e.edge_type != "HAS_ATTACHMENT"
            )
            self.assertEqual(new_edges, old["edges"], key)
            self.assertEqual(sorted(bundle.children["ConfluenceComment"]), old["comments"], key)

    def test_page_and_comment_texts(self):
        bundle = self.bundles()["101"]
        texts = {unit.owner_id: unit for unit in bundle.texts}
        page = texts[PAGE]
        self.assertEqual(page.ctype, "confluence_page")
        self.assertEqual(
            page.chunks[0].text,
            "Title: Login runbook\nBody:\nSee ABC-12 and TC-5 and CVE-2022-1234 and ticket "
            "(https://acme.zendesk.com/agent/tickets/1001)\nstep one",
        )
        comment = texts[f"confluence:{SITE}:comment:503"]
        self.assertEqual(comment.chunks[0].text, "Cy\nTypo here")
        self.assertEqual(comment.parent, ("ConfluencePage", PAGE))
        self.assertNotIn(f"confluence:{SITE}:comment:502", texts)
        attributes = {(v.vertex_type, v.vertex_id): v.attributes for v in bundle.vertices}
        inline = attributes[("ConfluenceComment", f"confluence:{SITE}:comment:503")]
        self.assertEqual((inline["comment_type"], inline["resolution"]), ("inline", "open"))
        self.assertEqual(attributes[("ConfluenceComment", f"confluence:{SITE}:comment:501")]["comment_type"], "footer")

    def test_a_comment_hash_covers_only_its_body(self):
        first = {u.owner_id: u.content_hash for u in self.bundles()["101"].texts}
        self.api.details["101"]["title"] = "Renamed"
        second = {u.owner_id: u.content_hash for u in self.bundles()["101"].texts}
        self.assertNotEqual(first[PAGE], second[PAGE])
        self.assertEqual(first[f"confluence:{SITE}:comment:501"], second[f"confluence:{SITE}:comment:501"])

    def test_a_comment_failure_makes_the_page_incomplete(self):
        self.api.fail["/101/inline-comments"] = 500
        bundle = self.bundles()["101"]
        self.assertFalse(bundle.complete)
        self.assertEqual(bundle.children, {})

    def test_a_page_detail_failure_fails_the_page(self):
        self.api.fail["/pages/101"] = 400
        bundle = self.bundles()["101"]
        self.assertIsNotNone(bundle.error)

    # -- calls -------------------------------------------------------------

    def test_pages_follow_the_next_link_and_the_cql_has_filters_and_since(self):
        adapter = self.adapter()
        pushdown = {"space": ["ENG", "OPS"], "content_type": ["page"]}
        pages = list(adapter.iter_pages(pushdown, datetime(2026, 1, 2, 8, 5, tzinfo=UTC), None))
        self.assertEqual([[r["id"] for r in page.records] for page in pages], [["101"], ["202"]])
        searches = [q for p, q in self.api.calls if p == "/wiki/rest/api/content/search"]
        self.assertEqual(
            searches[0]["cql"],
            'type in (page, blogpost) AND space in ("ENG", "OPS") AND type in (page) '
            'AND lastModified >= "2026-01-02 08:05" ORDER BY lastModified ASC',
        )
        self.assertEqual(searches[0]["expand"], "version,space")
        self.assertEqual(searches[1]["cursor"], "n2")

    def test_a_first_run_starts_at_the_updated_filter(self):
        adapter = self.adapter(confluence_source(updated={"after": "2026-01-03T00:00:00+00:00"}))
        list(adapter.iter_pages({}, None, None))
        cql = next(q for p, q in self.api.calls if p == "/wiki/rest/api/content/search")["cql"]
        self.assertEqual(cql, 'type in (page, blogpost) AND lastModified >= "2026-01-03 00:00" ORDER BY lastModified ASC')

    def test_count_cql_is_built_from_the_filters(self):
        pushdown = {"space": ["ENG"], "updated": {"after": "2026-01-01T00:00:00+00:00"}}
        self.assertEqual(self.adapter().count(pushdown), 7)
        cql = next(q for p, q in self.api.calls if p == "/wiki/rest/api/search")["cql"]
        self.assertEqual(cql, 'type in (page, blogpost) AND space in ("ENG") AND lastModified >= "2026-01-01 00:00"')

    def test_pages_with_new_comments_are_found_by_the_comment_search(self):
        adapter = self.adapter()
        self.assertEqual(adapter.touched({}, None), [])
        self.assertEqual(adapter.touched({"space": ["ENG"]}, datetime(2026, 1, 2, tzinfo=UTC)), ["101"])
        cql = next(q for p, q in self.api.calls if q.get("cql", "").startswith("type = comment"))["cql"]
        self.assertEqual(cql, 'type = comment AND space in ("ENG") AND lastModified >= "2026-01-02 00:00" ORDER BY lastModified ASC')

    def test_space_choices_follow_a_wiki_relative_next_link(self):
        self.assertEqual(
            self.adapter().choices("space"),
            [{"value": "ENG", "label": "Engineering (ENG)"}, {"value": "OPS", "label": "Operations (OPS)"}],
        )

    def test_connection_test_reports_the_account(self):
        result = self.adapter().test_connection()
        self.assertEqual(result["account"], {"id": "me", "name": "Me", "email": "me@acme.com"})

    def test_fetch_by_ids_reads_the_search(self):
        rows = self.adapter().fetch(["202", "999"])
        self.assertEqual([row["id"] for row in rows], ["202"])

    # -- the engine --------------------------------------------------------

    def test_a_full_sync_writes_pages_comments_people_and_references(self):
        graph = GraphWithValues()
        graph.edge_type_names = {REFERENCES}
        graph.vertices["Organization"] = {"organization:acme.com": {"domain": "acme.com"}}
        graph.vertices["Person"] = {"jira:user:u3": {"display_name": "Cy"}}
        source = confluence_source()
        result = self.engine(graph, source).run()
        self.assertEqual(result["records_written"], 2)
        self.assertEqual(graph.count("ConfluencePage"), 2)
        self.assertEqual(
            sorted(t for _, t in graph.targets("ConfluencePage", PAGE, "HAS_COMMENT")),
            [f"confluence:{SITE}:comment:501", f"confluence:{SITE}:comment:503"],
        )
        self.assertEqual(graph.chunk_texts("ConfluenceComment", f"confluence:{SITE}:comment:501"), ["Ann\nWorks now"])
        # The Jira and Zendesk definitions recognize ABC-12 (a known
        # project) and the acme ticket URL; Confluence names neither.
        self.assertEqual(
            self.references(graph),
            [("JiraIssue", "jira:abc-12:issue", "key"), ("ZendeskTicket", "zendesk:acme:ticket:1001", "url")],
        )
        self.assertEqual(
            graph.vertices["JiraIssue"],
            # No project_key: an ingested issue is one whose project_key is set.
            {"jira:abc-12:issue": {"issue_key": "ABC-12", "content_hash": "placeholder"}},
        )
        self.assertEqual(graph.vertices["ZendeskTicket"]["zendesk:acme:ticket:1001"]["content_hash"], "placeholder")
        # TC-5 is not a known Jira project yet: it waits. CVE-2022-1234 is
        # not an issue key at all.
        waiting = sorted(entry["values"]["key"] for entry in result_waiting(self.root) if entry.get("values"))
        self.assertEqual(waiting, ["TC-5"])
        self.assertEqual((result["references_waiting"], result["urls_kept"]), (1, 0))
        # A person without an email is the Jira person with the same account.
        self.assertEqual(
            graph.targets("ConfluenceComment", f"confluence:{SITE}:comment:503", "authored"),
            [("Person", "jira:user:u3")],
        )
        self.assertNotIn(f"confluence:{SITE}:user:u3", graph.vertices["Person"])
        # Membership only to an organization already stored.
        self.assertEqual(
            sorted(t for _, t in graph.targets("Organization", "organization:acme.com", "member")),
            ["person:ann@acme.com", "person:bob@acme.com"],
        )
        self.assertEqual(graph.targets("ConfluencePage", PAGE, "HAS_ATTACHMENT"), [("Attachment", f"confluence:{SITE}:attachment:att9")])
        self.assertEqual(source.sync.last_key, "202")
        self.assertEqual(source.sync.checkpoint, datetime(2026, 1, 3, 10, tzinfo=UTC))

    def test_urls_no_connector_recognizes_are_counted_apart(self):
        graph = GraphWithValues()
        graph.edge_type_names = {REFERENCES}
        engine = self.engine(graph)
        engine.run()
        engine.references.waiting().append(
            {"owner": engine.owner, "source_type": "ConfluencePage", "source_id": PAGE,
             "origin": "text", "url": "https://ci.example.com/job/1", "via": "url"}
        )
        result = engine._result()
        self.assertEqual((result["references_waiting"], result["urls_kept"]), (1, 1))

    def test_references_wait_until_the_other_schema_is_installed(self):
        graph = GraphWithValues()
        self.engine(graph).run()
        self.assertNotIn("JiraIssue", graph.vertices)
        self.assertEqual(self.references(graph), [])
        # Jira's schema arrives later: the next pass writes what waited.
        graph.edge_type_names = {REFERENCES}
        engine = self.engine(graph)
        engine._resolve_references()
        self.assertEqual(
            self.references(graph),
            [("JiraIssue", "jira:abc-12:issue", "key"), ("ZendeskTicket", "zendesk:acme:ticket:1001", "url")],
        )

    def test_a_stored_project_makes_its_keys_known(self):
        graph = GraphWithValues()
        graph.edge_type_names = {REFERENCES}
        graph.vertices["JiraIssue"] = {"jira:tc-1:issue": {"issue_key": "TC-1", "project_key": "TC", "summary": "Test case"}}
        self.engine(graph).run()
        self.assertIn(("JiraIssue", "jira:tc-5:issue", "key"), self.references(graph))
        self.assertNotIn("jira:cve-2022:issue", graph.vertices["JiraIssue"])

    def test_keys_wait_until_their_project_is_known(self):
        graph = GraphWithValues()
        graph.edge_type_names = {REFERENCES}
        self.engine(graph, others={}).run()
        self.assertEqual(self.references(graph), [])
        # Jira is configured on the graph later, with project ABC.
        engine = self.engine(graph)
        engine._resolve_references()
        self.assertIn(("JiraIssue", "jira:abc-12:issue", "key"), self.references(graph))

    def test_a_reference_to_a_stored_record_needs_no_placeholder(self):
        graph = GraphWithValues()
        graph.edge_type_names = {REFERENCES}
        graph.vertices["JiraIssue"] = {"jira:abc-12:issue": {"issue_key": "ABC-12", "summary": "Real", "content_hash": "h"}}
        self.engine(graph).run()
        self.assertEqual(graph.vertices["JiraIssue"]["jira:abc-12:issue"], {"issue_key": "ABC-12", "summary": "Real", "content_hash": "h"})
        self.assertIn(("JiraIssue", "jira:abc-12:issue", "key"), self.references(graph))

    def test_a_rerun_writes_only_what_changed(self):
        graph = GraphWithValues()
        source = confluence_source()
        self.engine(graph, source).run()
        page_chunks = graph.chunk_texts("ConfluencePage", PAGE)

        again = self.engine(graph, source).run()
        self.assertEqual((again["records_written"], again["texts_written"]), (0, 0))

        # A new comment: only that comment is embedded.
        self.api.footer["101"].append(
            {"id": "504", "version": {"authorId": "u2"}, "body": {"storage": {"value": "<p>Added later</p>"}}}
        )
        added = self.engine(graph, source).run()
        self.assertEqual((added["texts_written"], added["chunks_written"]), (1, 1))
        self.assertEqual(graph.chunk_texts("ConfluencePage", PAGE), page_chunks)

        # A deleted comment goes with its chunks.
        self.api.footer["101"] = [c for c in self.api.footer["101"] if c["id"] != "501"]
        removed = self.engine(graph, source).run()
        self.assertEqual(removed["children_deleted"], 1)
        self.assertNotIn(f"confluence:{SITE}:comment:501", graph.vertices["ConfluenceComment"])
        self.assertFalse(any("Works now" in c["text"] for c in graph.vertices["Content"].values()))

    def test_an_edited_page_replaces_its_chunks_and_references(self):
        graph = GraphWithValues()
        graph.edge_type_names = {REFERENCES}
        source = confluence_source()
        self.engine(graph, source).run()
        old_chunks = {cid for _, cid in graph.targets("ConfluencePage", PAGE, "HAS_CHUNK")}
        self.api.details["101"]["body"] = {"storage": {"value": "<p>No issues named now.</p>"}}
        self.engine(graph, source).run()
        new_chunks = {cid for _, cid in graph.targets("ConfluencePage", PAGE, "HAS_CHUNK")}
        self.assertTrue(new_chunks and not (old_chunks & new_chunks))
        self.assertFalse(old_chunks & set(graph.vertices["DocumentChunk"]))
        # The issue and ticket are no longer named; a comment still names nothing.
        self.assertEqual(self.references(graph), [])
        self.assertEqual(len(graph.chunk_texts("ConfluenceComment", f"confluence:{SITE}:comment:501")), 1)

    def test_a_page_with_missing_comments_is_fetched_again(self):
        self.api.fail["/101/footer-comments"] = 500
        graph = GraphWithValues()
        source = confluence_source()
        self.engine(graph, source).run()
        self.assertEqual(source.sync.pending_ids, ["101"])
        del self.api.fail["/101/footer-comments"]
        self.engine(graph, source).run()
        self.assertEqual(source.sync.pending_ids, [])
        self.assertIn(f"confluence:{SITE}:comment:501", graph.vertices["ConfluenceComment"])

    def test_filters_keep_only_the_chosen_content_types(self):
        graph = GraphWithValues()
        result = self.engine(graph, confluence_source(content_type=["blogpost"])).run()
        self.assertEqual(result["records_written"], 1)
        self.assertEqual(list(graph.vertices["ConfluencePage"]), [BLOG])


class TemplateFilterTests(unittest.TestCase):
    def test_find_returns_named_groups_once_each(self):
        scope = Scope({"text": ["See ABC-1, abc-1 and XY-22", "x"]})
        found = render("{text|find:(?P<key>[A-Z]+-\\d+)}", scope)
        self.assertEqual(found, [{"key": "ABC-1"}, {"key": "XY-22"}])

    def test_html_quote_format_pluck_after_before(self):
        scope = Scope({
            "html": "<h1>T</h1><p>a <a href='u'>l</a></p><script>x</script>",
            "names": ["A", 'B"q'],
            "when": "2026-01-02T03:04:59Z",
            "rows": [{"name": "x"}, {"name": ""}, {"name": "y"}],
            "email": "a@b.com",
            "key": "ABC-12",
        })
        self.assertEqual(render("{html|html}", scope), "T\na l (u)")
        self.assertEqual(render("{names|quote|join:, }", scope), '"A", "B\\"q"')
        self.assertEqual(render("{when|format:%Y-%m-%d %H:%M}", scope), "2026-01-02 03:04")
        self.assertEqual(render("{rows|pluck:name|join}", scope), "x, y")
        self.assertEqual(render("{email|after:@}", scope), "b.com")
        self.assertEqual(render("{key|before:-}", scope), "ABC")


if __name__ == "__main__":
    unittest.main()
