"""Entity extraction must not create vertices of connector record types."""

from __future__ import annotations

import json

from common.db.connector_types import connector_vertex_types


def _write(tmp_path, graph, config):
    folder = tmp_path / graph
    folder.mkdir()
    (folder / "data_sources.json").write_text(json.dumps(config))


def test_types_follow_the_connectors_configured_on_the_graph(tmp_path):
    _write(
        tmp_path,
        "G",
        {"sources": [{"id": "j"}], "zendesk_sources": [{"id": "z"}], "confluence_sources": []},
    )
    types = connector_vertex_types("G", str(tmp_path))
    assert {"JiraIssue", "ZendeskTicket", "ZendeskComment", "Person"} <= types
    assert "ConfluencePage" not in types


def test_graph_without_connectors_excludes_nothing(tmp_path):
    assert connector_vertex_types("Missing", str(tmp_path)) == set()
    assert connector_vertex_types("", str(tmp_path)) == set()
    _write(tmp_path, "Broken", {})
    (tmp_path / "Broken" / "data_sources.json").write_text("not json")
    assert connector_vertex_types("Broken", str(tmp_path)) == set()
