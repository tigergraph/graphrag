"""Custom connectors: definitions added to one graph from the UI."""

import asyncio
import json

import pytest

from connectors.framework import custom
from connectors.framework import prompts as connector_prompts
from connectors.framework.definition import load_builtin
from connectors.framework.references import graph_definitions
from connectors.prompt_selection import guidance_for, selected_connectors


def helpdesk() -> dict:
    """A connector the framework has never seen: Zendesk's JSON renamed."""
    raw = load_builtin("zendesk").model_dump(by_alias=True, mode="json")
    raw.update(type="helpdesk", label="Helpdesk", file_key="helpdesk_sources")
    return json.loads(json.dumps(raw).replace("Zendesk", "Helpdesk").replace("zendesk", "helpdesk"))


@pytest.fixture
def root(tmp_path):
    (tmp_path / "G").mkdir()
    return tmp_path


def test_a_valid_definition_is_saved_on_its_graph_only(root):
    raw = helpdesk()
    definition = custom.validate(raw, root, "G")
    custom.save(root, "G", definition, raw)
    assert [d.type for d in custom.custom_definitions(root, "G")] == ["helpdesk"]
    assert custom.custom_definitions(root, "Other") == []
    # References and prompts see it through the graph's definitions.
    assert "helpdesk" in [d.type for d in graph_definitions(root, "G")]
    assert "helpdesk" not in [d.type for d in graph_definitions(root, "Other")]
    assert custom.delete(root, "G", "helpdesk")
    assert custom.custom_definitions(root, "G") == []


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda raw: raw.update(type="zendesk"), "built-in"),
        (lambda raw: raw["api"].update(base_url="http://{$conn.subdomain}.example.com"), "https://"),
        (lambda raw: raw.update(file_key="jira_sources"), "file_key"),
        (lambda raw: raw.update(file_key="connector_definitions"), "file_key"),
        (lambda raw: raw.update(label="Jira Cloud"), "already called"),
        (lambda raw: raw.update(adapter="python"), "REST adapter"),
    ],
)
def test_a_definition_that_would_clash_is_refused(root, change, message):
    raw = helpdesk()
    change(raw)
    with pytest.raises(custom.DefinitionError, match=message):
        custom.validate(raw, root, "G")


def test_a_record_type_of_another_connector_is_refused(root):
    raw = helpdesk()
    raw["records"][0]["name"] = "JiraIssue"
    with pytest.raises(custom.DefinitionError):
        custom.validate(raw, root, "G")


def test_shared_entity_types_can_be_reused(root):
    raw = helpdesk()
    entities = [r["name"] for r in raw["records"] if r["role"] == "entity"]
    assert "Person" in entities
    custom.validate(raw, root, "G")


def test_the_type_cannot_change_when_editing(root):
    raw = helpdesk()
    custom.save(root, "G", custom.validate(raw, root, "G"), raw)
    raw2 = dict(raw, type="helpdesk2", file_key="helpdesk2_sources", label="Helpdesk 2")
    with pytest.raises(custom.DefinitionError, match="cannot change"):
        custom.validate(raw2, root, "G", replacing="helpdesk")
    # Editing keeps its own file_key and label.
    custom.validate(raw, root, "G", replacing="helpdesk")


def test_an_invalid_definition_says_why(root):
    with pytest.raises(custom.DefinitionError):
        custom.validate({"type": "x"}, root, "G")
    with pytest.raises(custom.DefinitionError, match="JSON object"):
        custom.validate([1], root, "G")


def test_guidance_covers_the_custom_connectors_of_the_requests_graph(root, monkeypatch):
    raw = helpdesk()
    custom.save(root, "G", custom.validate(raw, root, "G"), raw)
    seen = {}

    async def app(scope, receive, send):
        seen["selected"] = selected_connectors("Summarize helpdesk ticket 42")
        seen["planner"] = guidance_for("Is helpdesk ticket 42 linked to ABC-1?", "planner")

    monkeypatch.setattr(connector_prompts, "_CONFIG_ROOT", root)
    middleware = connector_prompts.GraphFromPath(app)
    asyncio.run(middleware({"type": "http", "path": "/G/agent/chat"}, None, None))
    assert seen["selected"] == {"helpdesk"}
    assert "## Helpdesk guidance" in seen["planner"]
    assert "## Helpdesk and Jira reference guidance" in seen["planner"]
    # Another graph's request does not see it.
    (root / "Other").mkdir()
    asyncio.run(middleware({"type": "websocket", "path": "/ui/Other/chat"}, None, None))
    assert "helpdesk" not in seen["selected"]


def test_the_middleware_ignores_path_parts_that_are_not_graph_names(root, monkeypatch):
    seen = {}

    async def app(scope, receive, send):
        seen["graph"] = connector_prompts._GRAPH.get()

    monkeypatch.setattr(connector_prompts, "_CONFIG_ROOT", root / "G")
    asyncio.run(connector_prompts.GraphFromPath(app)({"type": "http", "path": "/../ui"}, None, None))
    assert seen["graph"] == ""
