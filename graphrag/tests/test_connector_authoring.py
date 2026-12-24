"""Writing a connector: shared types by name, three files in a folder,
errors that name the mistake, and a trial read before anything is stored."""

import copy
import json

import httpx
import pytest

from connectors.framework import definition as definition_module
from connectors.framework import shared_types
from connectors.framework.check import check_records
from connectors.framework.definition import builtin_types, load_builtin, parse
from connectors.framework.engine import SyncEngine
from connectors.framework.rest_adapter import RestAdapter
from connectors.framework.schema import proposal
from connectors.framework.source import DataSource
from test_connector_framework import ConfigStore, FakeEmbeddings, FakeGraph

SCHEMA = {
    "records": [
        {"name": "WikiPage", "role": "root", "description": "A page of the team wiki.",
         "id_template": "team_wiki:page:{id}", "key_attribute": "page_id", "has_text": True,
         "attributes": [{"name": "page_id"}, {"name": "title"}, {"name": "updated"}],
         "map": {"attributes": {"page_id": "{id}", "title": "{title}", "updated": "{updated_at}"},
                 "text": ["{title}", "{body|html}"]}},
        {"use": "Person"},
        {"use": "Attachment", "fields": {"id": "id", "name": "filename", "url": "link"}},
    ],
    "edges": [
        {"name": "written_by", "source": "WikiPage", "target": "Person",
         "map": [{"source": {"ref": "root"}, "target": {"record": "Person", "from": "{author}"}}]},
        {"name": "HAS_ATTACHMENT", "source": "WikiPage", "target": "Attachment",
         "map": [{"each": "files", "source": {"ref": "root"}, "target": {"record": "Attachment"}}]},
    ],
}
LOADING = {
    "connection": [{"name": "api_token", "label": "API token", "kind": "secret"}],
    "checkpoint": {"field": "updated_at"},
    "filters": [{"name": "updated", "label": "Changed on or after", "path": "updated_at", "op": "range", "value_kind": "date"}],
    "api": {
        "base_url": "https://wiki.example.com/api",
        "auth": {"kind": "bearer", "secret": "{$conn.api_token}"},
        "test": {"path": "/me"},
        "list": {"path": "/pages", "items": "results", "paging": {"next_url": ["next"]}},
    },
}
QUERIES = {"prompts": {"name": "Team Wiki", "record": "wiki page", "selected_by": [r"\bwiki\b"],
                       "field_notes": {"WikiPage": "updated is when the page last changed."}, "show": {"WikiPage": ["title"]}}}
PAGE = {"id": 1, "title": "Guide", "body": "<p>How to start</p>", "updated_at": "2026-12-01T10:00:00Z",
        "author": {"name": "Ann", "email": "Ann@acme.com"}, "files": [{"id": 7, "filename": "a.pdf", "link": "https://x/a.pdf"}]}


def wiki(change=None):
    raw = copy.deepcopy({"type": "team_wiki", **SCHEMA, **LOADING, **QUERIES})
    if change:
        change(raw)
    return raw


def adapter(definition, pages, requests=None):
    def reply(request):
        if requests is not None:
            requests.append(str(request.url))
        number = int(request.url.params.get("page", 1))
        more = f"https://wiki.example.com/api/pages?page={number + 1}" if number < len(pages) else None
        return httpx.Response(200, json={"results": pages[number - 1], "next": more})

    source = DataSource.model_validate({"id": "w", "type": definition.type, "display_name": "W", "connection": {"api_token": "k"}})
    return source, RestAdapter(definition, source, chunk=lambda text: [text], transport=httpx.MockTransport(reply), sleep=lambda _: None)


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(definition_module, "DEFINITIONS_DIR", tmp_path)

    def write(name, files):
        (tmp_path / name).mkdir(exist_ok=True)
        for file, content in files.items():
            (tmp_path / name / file).write_text(content if isinstance(content, str) else json.dumps(content))

    return write


# -- shared types ----------------------------------------------------------


def test_a_shared_type_has_the_attributes_the_built_in_connectors_give_it():
    expected = {name: set(spec["attributes"]) for name, spec in shared_types.shared_types().items()}
    for connector in builtin_types():
        for record in load_builtin(connector).records:
            if record.name in expected:
                assert {a.name for a in record.attributes} == expected[record.name], (connector, record.name)
                assert all(a.type == "STRING" for a in record.attributes)


def test_a_person_and_organization_get_the_ids_other_connectors_give_them():
    raw = wiki(lambda r: r["records"].append({"use": "Organization", "fields": {"email": "email", "id": "org"}}))
    definition = parse(raw)
    assert definition.vertex_id("Person", {"email": " Ann@Acme.com "}) == "person:ann@acme.com"
    assert definition.vertex_id("Person", {"id": 5}) == "team_wiki:user:5"
    assert definition.vertex_id("Organization", {"email": "Ann@Acme.com"}) == "organization:acme.com"
    assert definition.vertex_id("Organization", {"org": 3}) == "team_wiki:org:3"


@pytest.mark.parametrize("entry, message", [
    ({"use": "Persn"}, "no shared type 'Persn'; use one of: Person, Organization, Attachment"),
    ({"use": "Person", "fields": {"mail": "mail"}}, "unknown field 'mail'; use one of: email, name, id"),
    ({"use": "Person", "fields": {"name": "n"}}, "give email or id in fields"),
    ({"use": "Person", "attributes": []}, "unknown setting 'attributes'"),
])
def test_a_wrong_use_says_what_is_allowed(entry, message):
    with pytest.raises(ValueError, match=message):
        parse(wiki(lambda r: r["records"].__setitem__(1, entry)))


# -- mistakes ----------------------------------------------------------------


@pytest.mark.parametrize("change, message", [
    (lambda r: r["edges"][0]["map"][0]["target"].update(each="author"), "edges.written_by.map.0.target: unknown setting 'each'"),
    (lambda r: r["api"]["list"].update(item="results"), "api.list: unknown setting 'item'; did you mean 'items'"),
    (lambda r: r.update(record=[]), "unknown setting 'record'; did you mean 'records'"),
    (lambda r: r["edges"][0]["map"][0]["target"].update({"from": "author"}), r"write \{author\} to read the field author"),
    (lambda r: r["records"][0].update(id_template="page"), "records.WikiPage: id_template must contain a field"),
    (lambda r: r["records"][0]["map"].pop("text"), "records.WikiPage: has_text is set, so map needs text"),
    (lambda r: r["records"][0]["map"]["attributes"].update(titel="{title}"), "map fills 'titel', which is not one of its attributes"),
    (lambda r: r["records"][0].pop("map"), "records.WikiPage: add map"),
    (lambda r: r["edges"][0].pop("map"), "edges.written_by: add map"),
    (lambda r: r["edges"][0]["map"][0]["target"].update(record="Attachment"), "the target in map is Attachment, but the edge says Person"),
    (lambda r: r["api"].update(key="id"), r"api.key is a template: write \{id\}"),
    (lambda r: r["api"].update(since_filter="changed"), "api.since_filter: there is no filter called 'changed'"),
    (lambda r: r["prompts"]["show"].update(WikiPage=["name"]), "prompts.show.WikiPage: 'name' is not one of its attributes"),
])
def test_a_mistake_is_named_with_its_place(change, message):
    with pytest.raises(ValueError, match=message):
        parse(wiki(change))


def test_secrets_stay_out_of_the_file_unless_the_definition_says_so():
    assert parse(wiki()).store_secrets is False


# -- three files ---------------------------------------------------------------


def test_a_folder_of_three_files_is_a_connector_and_loads_its_records(folder, tmp_path):
    folder("team_wiki", {"schema.json": SCHEMA, "loading.json": LOADING, "queries.json": QUERIES})
    assert builtin_types() == ["team_wiki"]
    definition = load_builtin("team_wiki")
    assert (definition.label, definition.file_key, definition.adapter) == ("Team Wiki", "team_wiki_sources", "rest")
    source, api = adapter(definition, [[PAGE], [{**PAGE, "id": 2, "files": []}]])
    graph = FakeGraph()
    (tmp_path / "configs" / "g").mkdir(parents=True)
    result = SyncEngine("g", source, definition, api, graph, ConfigStore(str(tmp_path / "configs")), embeddings=FakeEmbeddings()).run()
    assert result["records_written"] == 2
    assert set(graph.vertices["WikiPage"]) == {"team_wiki:page:1", "team_wiki:page:2"}
    assert set(graph.vertices["Person"]) == {"person:ann@acme.com"}
    assert graph.vertices["Attachment"]["team_wiki:attachment:7"]["parent_id"] == "1"
    assert {edge[2] for edge in graph.edges} >= {"written_by", "HAS_ATTACHMENT", "HAS_CHUNK"}


def test_queries_are_optional(folder):
    folder("team_wiki", {"schema.json": SCHEMA, "loading.json": LOADING})
    assert load_builtin("team_wiki").prompts is None


@pytest.mark.parametrize("files, message", [
    ({"schema.json": {**SCHEMA, "filters": []}, "loading.json": LOADING}, "schema.json: unknown setting 'filters'; it belongs in loading.json"),
    ({"schema.json": SCHEMA}, "team_wiki/loading.json is missing"),
    ({"schema.json": SCHEMA, "loading.json": LOADING, "query.json": {}}, "a connector folder holds schema.json, loading.json, queries.json"),
    ({"schema.json": "{", "loading.json": LOADING}, "team_wiki/schema.json is not valid JSON"),
])
def test_a_wrong_folder_says_which_file(folder, files, message):
    folder("team_wiki", files)
    with pytest.raises(ValueError, match=message):
        load_builtin("team_wiki")


def test_one_connector_cannot_be_both_a_file_and_a_folder(folder, tmp_path):
    folder("team_wiki", {"schema.json": SCHEMA, "loading.json": LOADING})
    (tmp_path / "team_wiki.json").write_text("{}")
    with pytest.raises(ValueError, match="defined twice"):
        load_builtin("team_wiki")


# -- trial read --------------------------------------------------------------


def test_the_check_shows_what_would_be_stored_and_stops_early():
    definition, requests = parse(wiki()), []
    _, api = adapter(definition, [[{**PAGE, "id": n} for n in range(page * 10, page * 10 + 10)] for page in range(1, 4)], requests)
    result = check_records(definition, api, {})
    assert (result["ok"], result["records_read"], len(requests)) == (True, 5, 1)
    types = {entry["name"]: entry for entry in result["types"]}
    assert (types["WikiPage"]["count"], types["Person"]["count"]) == (5, 1)
    assert types["WikiPage"]["attributes"]["title"] == "Guide"
    assert "How to start" in types["WikiPage"]["text"]
    assert result["edges"] == {"written_by": 5, "HAS_ATTACHMENT": 5}
    assert result["problems"] == [] and result["notes"] == []


@pytest.mark.parametrize("change, field, message", [
    (lambda r: r["api"]["list"].update(items="pages"), "problems", "returned no records"),
    (lambda r: r["records"][0]["map"].update(text=["{content}"]), "problems", "WikiPage: no text was found"),
    (lambda r: r["records"][0]["map"]["attributes"].update(title="{name}"), "notes", "WikiPage: nothing was found for title."),
    (lambda r: r["edges"][0]["map"][0]["target"].update({"from": "{owner}"}), "notes", "No Person was found"),
    (lambda r: r["checkpoint"].update(field="changed"), "notes", "every ingest reads all records again"),
])
def test_the_check_says_what_is_missing(change, field, message):
    definition = parse(wiki(change))
    _, api = adapter(definition, [[PAGE]])
    result = check_records(definition, api, {})
    assert any(message in text for text in result[field]), result
    assert result["ok"] is (field == "notes")


def test_the_schema_of_a_shared_type_can_join_an_installed_one():
    ours = {v.name: {a.name for a in v.attributes} for v in proposal(parse(wiki()), set(), []).vertices}
    theirs = {v.name: {a.name for a in v.attributes} for v in proposal(load_builtin("jira"), set(), []).vertices}
    assert ours["Person"] == theirs["Person"] and ours["Attachment"] == theirs["Attachment"]
