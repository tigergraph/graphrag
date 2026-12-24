"""Jira runs from connectors/definitions/jira.json through the one REST
adapter and the one sync engine. These tests check the definition against a
fake Jira API and against what the old Jira mapper wrote."""

import json
import os
import unittest
from datetime import datetime, timezone

import httpx

from connectors.framework.definition import load_builtin
from connectors.framework.engine import SyncEngine
from connectors.framework.links import PendingLinks
from connectors.framework.rest_adapter import RestAdapter
from connectors.framework.source import DataSource

import jira_fake
from jira_fake import ISSUES, SITE, FakeJira
from test_connector_framework import FakeEmbeddings, FakeGraph, FakeStore

UTC = timezone.utc
ISSUE1 = "jira:abc-1:issue"
ISSUE2 = "jira:abc-2:issue"
OLD = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "jira_old_mapper.json")))


def jira_source(story_points="customfield_10016", **scope) -> DataSource:
    scope.setdefault("project", ["ABC"])
    return DataSource.model_validate(
        {
            "id": "j",
            "type": "jira",
            "display_name": "Jira",
            "connection": {"site": SITE, "email": "me@acme.com", "api_token": "t", "story_points_field": story_points},
            "scope": scope,
        }
    )


def whole(text: str) -> list[str]:
    return [text]


# The old mapper dropped log output from comments longer than one chunk.
whole.size = 200


class JiraDefinitionTests(unittest.TestCase):
    def setUp(self):
        self.definition = load_builtin("jira")
        self.api = FakeJira()

    def adapter(self, source=None):
        return RestAdapter(
            self.definition,
            source or jira_source(),
            chunk=whole,
            transport=httpx.MockTransport(self.api),
            sleep=lambda _: None,
        )

    def bundles(self, source=None):
        adapter = self.adapter(source)
        return {bundle.key: bundle for bundle in adapter.to_bundles([json.loads(json.dumps(i)) for i in ISSUES])}

    def engine(self, graph, source=None, **kwargs):
        source = source or jira_source()
        return SyncEngine("g", source, self.definition, self.adapter(source), graph, FakeStore(), embeddings=FakeEmbeddings(), **kwargs)

    def calls(self, path):
        return [call for call in self.api.calls if call[1] == path]

    # -- the definition ----------------------------------------------------

    def test_the_definition_loads_and_comments_keep_no_body(self):
        names = [a.name for a in self.definition.record("JiraComment").attributes]
        self.assertNotIn("body", names)
        self.assertEqual(self.definition.link_edges(), ["part_of", "relates_to"])

    # -- mapping, compared with the old mapper -----------------------------

    def test_issues_match_the_old_mapper(self):
        bundles = self.bundles()
        for key, old in OLD.items():
            bundle = bundles[key]
            new_vertices = {(v.vertex_type, v.vertex_id): v.attributes for v in bundle.vertices}
            for vertex_type, vertex_id, attributes in old["vertices"]:
                if vertex_type == "JiraChange":
                    continue  # ids changed; compared below
                if vertex_type == "JiraIssue" and vertex_id != bundle.root_id:
                    # A linked issue is a link now, not a vertex of this record.
                    continue
                expected = dict(attributes)
                if vertex_type == "JiraComment":
                    expected.pop("body")  # comment text lives in chunks only
                self.assertEqual(new_vertices.get((vertex_type, vertex_id)), expected, (key, vertex_id))
            old_changes = sorted(
                {k: v for k, v in a.items() if k != "change_id"}.items() for t, _, a in old["vertices"] if t == "JiraChange"
            )
            new_changes = sorted(
                {k: v for k, v in a.items() if k != "change_id"}.items()
                for (t, _), a in new_vertices.items()
                if t == "JiraChange"
            )
            self.assertEqual(new_changes, old_changes, key)
            texts = {unit.owner_id: [chunk.text for chunk in unit.chunks] for unit in bundle.texts}
            # The issue's text is the old first fact; each change's text is
            # one of the old change facts.
            self.assertEqual(texts[bundle.root_id], [old["facts"][0].strip()])
            change_texts = sorted(t for unit in bundle.texts if unit.owner_type == "JiraChange" for t in [c.text for c in unit.chunks])
            self.assertEqual(change_texts, sorted(f.strip() for f in old["facts"] if "Summary:" not in f))
            for comment_id, chunks in old["comments"].items():
                self.assertEqual(texts[comment_id], chunks, comment_id)
            old_edges = sorted(
                (e[0], e[2], e[3], e[4], json.dumps(e[5], sort_keys=True)) for e in old["edges"] if e[0] != "JiraChange"
            )
            new_edges = sorted(
                (e.source_type, e.edge_type, e.target_type, e.target_id, json.dumps(e.attributes, sort_keys=True))
                for e in bundle.edges
                # HAS_ATTACHMENT is new: the old code linked attachments by parent_id only.
                if e.source_type != "JiraChange" and e.edge_type != "HAS_ATTACHMENT"
            )
            self.assertEqual(new_edges, old_edges, key)

    def test_bot_and_empty_comments_are_left_out(self):
        bundle = self.bundles()["ABC-1"]
        self.assertNotIn("jira:comment:c2", bundle.children["JiraComment"])
        self.assertEqual(bundle.children["JiraComment"], ["jira:comment:c1", "jira:comment:c3"])

    def test_comments_beyond_the_first_page_are_fetched_by_offset(self):
        self.bundles()
        starts = [call[2]["startAt"] for call in self.calls("/rest/api/3/issue/10001/comment")]
        self.assertEqual(starts, ["0", "1", "2"])
        # The other issue had all its comments inline: no call.
        self.assertEqual(self.calls("/rest/api/3/issue/10002/comment"), [])

    def test_changelogs_come_in_one_batch_call_paged_by_body_token(self):
        bundles = self.bundles()
        calls = self.calls("/rest/api/3/changelog/bulkfetch")
        self.assertEqual([call[3].get("nextPageToken") for call in calls], [None, "1", "2"])
        self.assertEqual(calls[0][3]["issueIdsOrKeys"], ["10001", "10002"])
        self.assertEqual(bundles["ABC-1"].children["JiraChange"], ["jira:change:10001:h1:status", "jira:change:10001:h2:assignee"])
        self.assertEqual(bundles["ABC-2"].children["JiraChange"], ["jira:change:10002:h3:resolution"])

    def test_without_a_story_points_field(self):
        source = jira_source(story_points="")
        adapter = self.adapter(source)
        list(adapter.iter_pages({"project": ["ABC"]}, None, source.sync))
        fields = self.calls("/rest/api/3/search/jql")[0][2]["fields"]
        self.assertTrue(fields.endswith(",attachment"))
        bundle = adapter.to_bundles([json.loads(json.dumps(ISSUES[0]))])[0]
        root = next(v for v in bundle.vertices if v.vertex_id == ISSUE1)
        self.assertNotIn("story_points", root.attributes)

    # -- queries -----------------------------------------------------------

    def test_jql_from_the_filters(self):
        source = jira_source(status_category=["new", "done"], created={"after": "2026-01-01"})
        adapter = self.adapter(source)
        from connectors.framework.filters import Filters

        pushdown = Filters(self.definition, source.scope).pushdown()
        list(adapter.iter_pages(pushdown, None, source.sync))
        jql = self.calls("/rest/api/3/search/jql")[0][2]["jql"]
        self.assertEqual(
            jql,
            'project in ("ABC") AND created >= "2026-01-01" AND statusCategory in ("To Do", "Done") '
            "ORDER BY updated ASC, key ASC",
        )
        self.assertEqual(adapter.count(pushdown), 2)
        count_call = self.calls("/rest/api/3/search/approximate-count")[0]
        self.assertEqual(count_call[0], "POST")
        self.assertTrue(count_call[3]["jql"].startswith('project in ("ABC")'))

    def test_an_incremental_search_uses_the_account_time_zone(self):
        source = jira_source()
        adapter = self.adapter(source)
        since = datetime(2026, 1, 2, 9, 58, tzinfo=UTC)
        list(adapter.iter_pages({"project": ["ABC"]}, since, source.sync))
        jql = self.calls("/rest/api/3/search/jql")[0][2]["jql"]
        # 09:58 UTC is 15:28 in Asia/Kolkata, where Jira reads JQL dates.
        self.assertIn('updated >= "2026-01-02 15:28"', jql)

    def test_an_unknown_time_zone_falls_back_to_utc(self):
        self.api.time_zone = ""
        source = jira_source()
        adapter = self.adapter(source)
        list(adapter.iter_pages({"project": ["ABC"]}, datetime(2026, 1, 2, 9, 58, tzinfo=UTC), source.sync))
        self.assertIn('updated >= "2026-01-02 09:58"', self.calls("/rest/api/3/search/jql")[0][2]["jql"])

    def test_project_choices(self):
        choices = self.adapter().choices("project")
        self.assertEqual(choices, [{"value": "ABC", "label": "Alpha (ABC)"}, {"value": "XYZ", "label": "Other (XYZ)"}])

    def test_schema_preview_marks_what_is_new(self):
        from common.db.schema_utils import ExistingSchema
        from connectors.framework import schema as framework_schema

        existing = ExistingSchema(
            vertex_types={"Person", "JiraIssue"},
            edge_pairs={"authored": {("ZendeskComment", "Person")}},
            vertex_attributes={"Person": {"email": "STRING", "display_name": "STRING"}, "JiraIssue": {"issue_key": "STRING"}},
        )
        proposal = framework_schema.proposal(self.definition, existing.vertex_types)
        preview = framework_schema.preview(proposal, existing)
        vertices = {vertex["name"]: vertex for vertex in preview["vertices"]}
        self.assertEqual(vertices["JiraComment"]["state"], "new")
        self.assertEqual(vertices["JiraIssue"]["state"], "extended")
        self.assertIn("summary", vertices["JiraIssue"]["adds"])
        edges = {edge["name"]: edge for edge in preview["edges"]}
        self.assertEqual(edges["part_of"]["state"], "new")
        self.assertEqual(edges["authored"]["state"], "extended")
        self.assertEqual(edges["authored"]["adds"], ["JiraComment -> Person"])

    # -- the engine --------------------------------------------------------

    def test_a_full_sync(self):
        graph = FakeGraph()
        pending = PendingLinks()
        source = jira_source()
        result = self.engine(graph, source, pending=pending).run()
        self.assertEqual(result["records_written"], 2)
        self.assertEqual(sorted(t for _, t in graph.targets("JiraIssue", ISSUE1, "HAS_COMMENT")), ["jira:comment:c1", "jira:comment:c3"])
        self.assertEqual(len(graph.targets("JiraIssue", ISSUE1, "HAS_CHANGE")), 2)
        self.assertEqual(graph.chunk_texts("JiraComment", "jira:comment:c1"), ["Issue: ABC-1\nComment by Ann at 2026-01-01 10:00:00:\nReproduced on staging."])
        # As in the old connector, a parent or linked issue that is not
        # ingested (ABC-0, XYZ-9) is written as a placeholder and linked.
        self.assertEqual(
            sorted(t for _, t in graph.targets("JiraIssue", ISSUE1, "relates_to")),
            [ISSUE2, "jira:xyz-9:issue"],
        )
        self.assertEqual(graph.targets("JiraIssue", ISSUE1, "part_of"), [("JiraIssue", "jira:abc-0:issue")])
        self.assertEqual(graph.vertices["JiraIssue"]["jira:xyz-9:issue"]["content_hash"], "placeholder")
        self.assertEqual(pending.counts("jira/j"), {"part_of": {"pending": 0, "placeholder": 1}, "relates_to": {"pending": 0, "placeholder": 1}})
        self.assertEqual(graph.targets("JiraIssue", "jira:abc-1:issue", "HAS_ATTACHMENT"), [("Attachment", "jira:attachment:900")])
        self.assertEqual(source.sync.last_key, "ABC-2")
        self.assertEqual(source.sync.checkpoint, datetime(2026, 1, 3, 10, tzinfo=UTC))
        # A rerun writes nothing new.
        again = self.engine(graph, source, pending=pending).run()
        self.assertEqual(again["chunks_written"], 0)

    def test_placeholders_are_not_fetched_again_as_unfinished_issues(self):
        graph = FakeGraph()
        source = jira_source()
        self.engine(graph, source, pending=PendingLinks()).run()
        self.assertEqual(graph.vertices["JiraIssue"]["jira:xyz-9:issue"]["content_hash"], "placeholder")
        self.assertEqual(graph.vertices["JiraIssue"]["jira:abc-0:issue"]["summary"], "Auth epic")
        self.assertEqual(graph.targets("JiraIssue", ISSUE1, "part_of"), [("JiraIssue", "jira:abc-0:issue")])
        self.assertEqual(graph.keys_without_hash("JiraIssue", "issue_key"), [])
        self.api.calls.clear()
        self.engine(graph, source, pending=PendingLinks()).run()
        fetches = [c for c in self.calls("/rest/api/3/search/jql") if "key in" in c[2]["jql"]]
        self.assertEqual(fetches, [])

    def test_an_issue_whose_text_did_not_finish_is_fetched_again(self):
        graph = FakeGraph()
        source = jira_source()
        self.engine(graph, source, pending=PendingLinks()).run()
        graph.vertices["JiraIssue"][ISSUE2]["content_hash"] = ""
        source.sync.checkpoint = datetime(2026, 2, 1, tzinfo=UTC)
        self.api.calls.clear()
        self.engine(graph, source, pending=PendingLinks()).run()
        fetches = [c for c in self.calls("/rest/api/3/search/jql") if "key in" in c[2]["jql"]]
        self.assertEqual(len(fetches), 1)
        self.assertIn("key in (ABC-2)", fetches[0][2]["jql"])
        self.assertTrue(graph.vertices["JiraIssue"][ISSUE2]["content_hash"])

    def test_a_failed_changelog_call_writes_the_issue_and_fetches_it_again(self):
        self.api.fail["/rest/api/3/changelog/bulkfetch"] = 500
        graph = FakeGraph()
        source = jira_source()
        self.engine(graph, source, pending=PendingLinks()).run()
        self.assertIn(ISSUE1, graph.vertices["JiraIssue"])
        self.assertEqual(sorted(source.sync.pending_ids), ["ABC-1", "ABC-2"])


if __name__ == "__main__":
    unittest.main()
