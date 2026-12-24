"""A connector made from the UI form alone: the form becomes a definition,
and that definition syncs a made-up API through the shared engine."""

import copy
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from connectors.framework import custom
from connectors.framework.builder import DraftError, build
from connectors.framework.engine import SyncEngine
from connectors.framework.references import ReferenceIndex
from connectors.framework.rest_adapter import RestAdapter
from connectors.framework.schema import proposal
from connectors.framework.source import DataSource
from test_connector_framework import ConfigStore, FakeEmbeddings, FakeGraph

FORM = {
    "name": "Order Desk",
    "description": "Customer orders and the notes on them.",
    "api": {
        "base_url": "https://api.orders.example/v1",
        "auth": "api_key", "header": "X-API-Key",
        "list_path": "/orders", "items": "data.orders",
        "params": [{"name": "limit", "value": "2"}, {"name": "filter", "value": '[{"open": true}]'}],
        "paging": {"kind": "page", "param": "page"},
        "since": {"param": "changed_after", "format": "iso"},
    },
    "record": {
        "type_name": "CustomerOrder", "description": "One order", "id_path": "id",
        "fields": [
            {"name": "order_number", "path": "id"},
            {"name": "title", "path": "title", "searchable": True},
            {"name": "details", "path": "body.html", "kind": "html", "searchable": True},
            {"name": "total", "path": "total", "kind": "number", "description": "the price in euros"},
            {"name": "placed", "path": "placed", "kind": "time"},
        ],
        "links": [
            {"type_name": "Person", "edge": "ordered_by", "paths": {"email": "buyer_email", "name": "buyer_name"}},
            {"type_name": "Person", "edge": "handled_by", "paths": {"email": "agent.email", "name": "agent.name"}},
            {"type_name": "Shop", "edge": "sold_in", "paths": {"id": "shop.id", "name": "shop.name"}},
        ],
    },
    "updated_path": "changed",
    "link_template": "https://orders.example/o/{id}",
    "children": [
        {"type_name": "OrderNote", "description": "A note", "source": "call", "call_path": "/orders/{id}/notes",
         "items": "notes", "id_path": "id",
         "fields": [{"name": "text", "path": "text", "searchable": True}, {"name": "written", "path": "at", "kind": "time"}],
         "links": [{"type_name": "Person", "edge": "written_by", "paths": {"email": "by"}}]},
    ],
}


def order(number, title):
    return {"id": number, "title": title, "body": {"html": f"<p>About {title}</p>"}, "total": 9.5, "placed": 1767225600,
            "changed": f"2026-01-0{number}T10:00:00Z", "buyer_email": "Ann@Acme.com", "buyer_name": "Ann",
            "agent": {"name": "Bob", "email": "bob@acme.com"}, "shop": {"id": 7, "name": "Main"}}


class FakeOrders:
    rows = [order(1, "Lamp"), order(2, "Desk"), order(3, "Chair")]

    def __init__(self):
        self.calls = []

    def __call__(self, request):
        url = urlparse(str(request.url))
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.calls.append((url.path, query))
        assert request.headers["x-api-key"] == "k"
        if url.path == "/v1/orders":
            page = int(query.get("page", 1))
            return httpx.Response(200, json={"data": {"orders": self.rows[(page - 1) * 2: page * 2]}})
        number = url.path.split("/")[3]
        notes = [{"id": 1, "text": f"Note on {number}", "at": "2026-01-05T00:00:00Z", "by": "bob@acme.com"}]
        return httpx.Response(200, json={"notes": notes})


@pytest.fixture
def root(tmp_path):
    (tmp_path / "g").mkdir()
    return tmp_path


def form(**changes):
    return {**copy.deepcopy(FORM), **changes}


def source(definition):
    return DataSource.model_validate({"id": "s", "type": definition.type, "display_name": "S", "connection": {"api_token": "k"}})


def adapter(definition, api, src=None):
    return RestAdapter(definition, src or source(definition), chunk=lambda text: [text],
                       transport=httpx.MockTransport(api), sleep=lambda _: None)


def test_the_form_gives_a_valid_definition_with_the_users_name(root):
    raw = build(form())
    definition = custom.validate(raw, root, "g")
    assert (definition.type, definition.label) == ("order_desk", "Order Desk")
    assert {r.name for r in definition.records} == {"CustomerOrder", "OrderNote", "Person", "Shop"}
    schema = proposal(definition, set(), [])
    assert {"ordered_by", "handled_by", "sold_in", "HAS_ORDERNOTE", "written_by"} <= {e.name for e in schema.edges}
    # The form is kept with the definition, so it can be opened again.
    custom.save(root, "g", definition, raw)
    assert build(custom._raw(root, "g")["order_desk"]["draft"]) == raw
    assert definition.prompts.field_notes["CustomerOrder"] == "One order. total is the price in euros."


def test_a_connector_made_from_the_form_syncs(root):
    definition = custom.validate(build(form()), root, "g")
    api, graph, src = FakeOrders(), FakeGraph(), source(definition)
    result = SyncEngine("g", src, definition, adapter(definition, api, src), graph,
                        ConfigStore(str(root)), embeddings=FakeEmbeddings()).run()
    assert result["records_written"] == 3
    lists = [query for path, query in api.calls if path == "/v1/orders"]
    assert [query.get("page") for query in lists] == [None, "2", "3"]
    assert json.loads(lists[0]["filter"]) == [{"open": True}]
    assert "changed_after" not in lists[0]
    stored = graph.vertices["CustomerOrder"]["order_desk:customerorder:1"]
    assert (stored["order_number"], stored["total"], stored["placed"]) == ("1", 9.5, "2026-01-01T00:00:00Z")
    assert stored["url"] == "https://orders.example/o/1"
    # Two people named by separate fields and by an object stay apart.
    assert graph.targets("CustomerOrder", "order_desk:customerorder:1", "ordered_by") == [("Person", "person:ann@acme.com")]
    assert graph.targets("CustomerOrder", "order_desk:customerorder:1", "handled_by") == [("Person", "person:bob@acme.com")]
    # A note's author has no name there; the name stored earlier stays.
    assert graph.vertices["Person"]["person:bob@acme.com"]["display_name"] == "Bob"
    assert graph.vertices["Shop"]["order_desk:shop:7"]["name"] == "Main"
    assert graph.count("OrderNote") == 3
    assert "Note on 1" in graph.chunk_texts("OrderNote", "order_desk:ordernote:1:1")[0]
    # The next run asks only for what changed.
    api.calls.clear()
    SyncEngine("g", src, definition, adapter(definition, api, src), graph,
               ConfigStore(str(root)), embeddings=FakeEmbeddings()).run()
    assert api.calls[0][1]["changed_after"] == "2026-01-03T09:58:00Z"


def test_other_connectors_can_link_to_its_records(root):
    definition = custom.validate(build(form()), root, "g")
    found = ReferenceIndex([definition]).find(["see https://orders.example/o/42."])
    assert [(r.target_type, r.groups) for r in found] == [("CustomerOrder", {"id": "42"})]


def test_records_already_inside_the_main_one(root):
    raw = form()
    raw["children"][0].update(source="inside", inside_path="notes")
    definition = custom.validate(build(raw), root, "g")
    row = {**order(1, "Lamp"), "notes": [{"id": 5, "text": "Hi", "at": 1767225600, "by": "x@y.z"}]}
    [bundle] = adapter(definition, FakeOrders()).to_bundles([row])
    assert bundle.children["OrderNote"] == ["order_desk:ordernote:1:5"]


@pytest.mark.parametrize("paging, expected", [
    ({"kind": "next_url", "field": "links.next"}, {"next_url": ["links.next"]}),
    ({"kind": "cursor", "field": "meta.cursor", "param": "after"}, {"cursor": "meta.cursor", "cursor_param": "after", "keep_params": True}),
    ({"kind": "last_id", "param": "anchor", "stop": "done"},
     {"cursor": "{data.orders|last|get:id}", "cursor_param": "anchor", "keep_params": True, "stop": "done"}),
    ({"kind": "offset", "param": "start"}, {"offset_param": "start"}),
    ({"kind": "none"}, None),
])
def test_each_way_of_paging(paging, expected):
    raw = form()
    raw["api"]["paging"] = paging
    assert build(raw)["api"]["list"].get("paging") == expected


@pytest.mark.parametrize("change, message", [
    (lambda f: f.update(name=" "), "Connector name is required"),
    (lambda f: f["api"].update(base_url="http://x.example"), "https://"),
    (lambda f: f["api"].update(list_path="https://other.example/x"), "after the API address"),
    (lambda f: f["api"].update(header=""), "Header name"),
    (lambda f: f["record"].update(type_name="Customer Order"), "letters, digits"),
    (lambda f: f["record"]["fields"][1].update(name="order"), "reserves"),
    (lambda f: f["record"]["fields"][1].update(path="a|b}"), "not a field path"),
    (lambda f: [x.update(searchable=False) for x in f["record"]["fields"]], "searchable"),
    (lambda f: f["record"]["links"][0].update(paths={}), "give email or id"),
    (lambda f: f.update(link_template="https://orders.example/o"), "{id} once"),
])
def test_a_mistake_in_the_form_is_explained(change, message):
    raw = form()
    change(raw)
    with pytest.raises(DraftError, match=message.replace("{", r"\{")):
        build(raw)


def test_a_graphrag_type_name_is_refused(root):
    raw = form()
    raw["record"]["type_name"] = "Document"
    with pytest.raises(custom.DefinitionError, match="GraphRAG type"):
        custom.validate(build(raw), root, "g")


def test_a_second_connector_cannot_take_a_saved_ones_name(root):
    raw = build(form())
    custom.save(root, "g", custom.validate(raw, root, "g"), raw)
    with pytest.raises(custom.DefinitionError, match="already on this graph"):
        custom.validate(raw, root, "g")
    custom.validate(raw, root, "g", replacing="order_desk")


def test_shared_types_in_the_form_match_the_other_connectors(root):
    changed = form()
    changed["record"]["links"] += [
        {"type_name": "Organization", "edge": "bought_for", "paths": {"email": "buyer_email"}},
        {"type_name": "Attachment", "edge": "HAS_ATTACHMENT", "each": "files", "paths": {"id": "id", "name": "file", "url": "href"}},
    ]
    definition = custom.validate(build(changed), root, "g")
    order = {"id": 1, "title": "Lamp", "buyer_email": "ann@Acme.com", "files": [{"id": 4, "file": "a.pdf", "href": "https://x/a.pdf"}]}
    bundle = adapter(definition, FakeOrders())._bundle(order, "1", {}, complete=True)
    found = {(vertex.vertex_type, vertex.vertex_id): vertex.attributes for vertex in bundle.vertices}
    assert found[("Organization", "organization:acme.com")] == {"domain": "acme.com"}
    assert found[("Attachment", "order_desk:attachment:4")] == {"file_name": "a.pdf", "content_url": "https://x/a.pdf", "parent_id": "1"}
    assert {"bought_for", "HAS_ATTACHMENT", "ordered_by"} <= {edge.edge_type for edge in bundle.edges}
