"""Entity extraction must not create vertices of connector record types."""

from __future__ import annotations

from common.db.connector_types import connector_vertex_types
from connectors.framework.definition import load_builtin
from connectors.framework.source import DataSource
from connectors.framework.store import SourceStore


def _source(definition, source_id):
    return DataSource.model_validate({"id": source_id, "type": definition.type, "display_name": source_id})


def test_types_come_from_the_definitions_of_the_saved_sources(tmp_path):
    """Saving a connector's sources records the types its definition writes;
    entity extraction reads them without the connector code."""
    jira, zendesk, confluence = (load_builtin(name) for name in ("jira", "zendesk", "confluence"))
    SourceStore(jira, str(tmp_path)).save("G", [_source(jira, "j")])
    SourceStore(zendesk, str(tmp_path)).save("G", [_source(zendesk, "z")])
    SourceStore(confluence, str(tmp_path)).save("G", [])
    types = connector_vertex_types("G", str(tmp_path))
    assert set(jira.vertex_types()) | set(zendesk.vertex_types()) == types
    assert "ConfluencePage" not in types
    # Removing the last source of a connector stops excluding its types.
    SourceStore(zendesk, str(tmp_path)).save("G", [])
    assert "ZendeskTicket" not in connector_vertex_types("G", str(tmp_path))
    assert "JiraIssue" in connector_vertex_types("G", str(tmp_path))


def test_graph_without_connectors_excludes_nothing(tmp_path):
    assert connector_vertex_types("Missing", str(tmp_path)) == set()
    assert connector_vertex_types("", str(tmp_path)) == set()
    folder = tmp_path / "Broken"
    folder.mkdir()
    (folder / "data_sources.json").write_text("not json")
    assert connector_vertex_types("Broken", str(tmp_path)) == set()
