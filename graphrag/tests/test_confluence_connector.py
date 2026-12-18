"""Confluence connector: schema, client, and connection test."""

from __future__ import annotations

import json

import pytest

from connectors.confluence.client import (
    ConfluenceAPIError,
    ConfluenceClient,
    content_cql,
    wiki_base_url,
)
from connectors.confluence.html import storage_to_markdown
from connectors.confluence.links import issue_keys, known_issue_keys, zendesk_tickets
from connectors.confluence.mapper import ConfluenceMapper
from connectors.confluence.sync import ConfluenceSyncService
from connectors.prompt_selection import allows_type, guidance_for
from connectors.confluence.config import ConfluenceDataSource
from connectors.confluence.schema import (
    LINKS_ISSUE,
    LINKS_TICKET,
    confluence_schema_proposal,
    confluence_schema_status,
)
from connectors.confluence.service import ConnectorCallError, count_content
from connectors.confluence.service import test_connection as check_connection
from connectors.confluence.state import ConfluenceSourceStore
from connectors.jira.state import JiraSourceStore
from connectors.schema_reuse import can_reuse_vertex, must_remain_separate
from connectors.framework.definition import load_builtin
from connectors.framework.source import DataSource
from connectors.framework.store import SourceStore


def source(**overrides) -> ConfluenceDataSource:
    payload = {
        "id": "conf-acme",
        "display_name": "Acme Confluence",
        "connection": {
            "site": "https://acme.atlassian.net/wiki",
            "email": "svc@example.com",
            "api_token": "secret",
        },
        "scope": {
            "space_keys": ["DOCS"],
            "content_types": ["page"],
            "updated_after": "2026-07-01T00:00:00Z",
        },
    }
    payload.update(overrides)
    return ConfluenceDataSource.model_validate(payload)


def jira_source():
    from connectors.jira.config import JiraDataSource

    return JiraDataSource.model_validate(
        {
            "id": "jira-acme",
            "display_name": "Acme Jira",
            "connection": {
                "site_url": "https://acme.atlassian.net",
                "email": "svc@example.com",
                "api_token": "secret",
            },
            "scope": {"project_keys": ["PAY"]},
        }
    )


class Response:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}

    def json(self):
        return self._payload

    @property
    def is_error(self):
        return self.status_code >= 400


class FakeHttp:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.base_url = "https://acme.atlassian.net/wiki"

    def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        key = (method, path.split("?", 1)[0])
        handler = self.routes[key]
        return handler(kwargs)

    def close(self):
        pass


class SchemaConnection:
    def __init__(self, *, with_jira=False, with_zendesk=False, drop_document=False):
        names = set()
        if with_jira:
            names.add("JiraIssue")
        if with_zendesk:
            names.add("ZendeskTicket")
        proposal = confluence_schema_proposal(names)
        self.vertices = {
            "Document": {},
            "DocumentChunk": {},
            "Content": {},
            **{
                vertex.name: {
                    "PrimaryId": {"AttributeName": "id"},
                    "Attributes": [
                        {
                            "AttributeName": attribute.name,
                            "AttributeType": {"Name": attribute.type},
                        }
                        for attribute in vertex.attributes
                    ],
                }
                for vertex in proposal.vertices
            },
        }
        if with_jira:
            self.vertices["JiraIssue"] = {
                "PrimaryId": {"AttributeName": "id"},
                "Attributes": [
                    {
                        "AttributeName": "issue_key",
                        "AttributeType": {"Name": "STRING"},
                    }
                ],
            }
        if with_zendesk:
            self.vertices["ZendeskTicket"] = {
                "PrimaryId": {"AttributeName": "id"},
                "Attributes": [
                    {
                        "AttributeName": "ticket_id",
                        "AttributeType": {"Name": "STRING"},
                    }
                ],
            }
        if drop_document:
            self.vertices.pop("Document")
        self.edges = {
            edge.name: {
                "FromVertexTypeName": edge.pairs[0][0],
                "ToVertexTypeName": edge.pairs[0][1],
                "IsDirected": edge.directed,
                "Attributes": [],
                "EdgePairs": [
                    {"From": pair_source, "To": target}
                    for pair_source, target in edge.pairs
                ],
            }
            for edge in proposal.edges
        }
        self.edges["CONTAINS_ENTITY"] = {
            "FromVertexTypeName": "*",
            "ToVertexTypeName": "*",
            "IsDirected": True,
            "EdgePairs": [
                {"From": container, "To": name}
                for name in ("ConfluencePage", "ConfluenceComment")
                for container in ("Document", "DocumentChunk")
            ],
        }
        self.edges["HAS_CHILD"] = {
            "FromVertexTypeName": "Document",
            "ToVertexTypeName": "DocumentChunk",
            "IsDirected": True,
        }
        self.edges["HAS_CONTENT"] = {
            "FromVertexTypeName": "DocumentChunk",
            "ToVertexTypeName": "Content",
            "IsDirected": True,
        }

    def getVertexTypes(self):
        return list(self.vertices)

    def getVertexType(self, name):
        return self.vertices[name]

    def getEdgeTypes(self):
        return list(self.edges)

    def getEdgeType(self, name):
        return self.edges[name]


def test_site_is_stored_as_the_host():
    saved = source()
    assert saved.connection.site == "acme.atlassian.net"
    assert wiki_base_url(saved.connection.site) == "https://acme.atlassian.net/wiki"
    with pytest.raises(ValueError, match="site must be"):
        source(connection={"site": "https://acme.atlassian.net/wiki/spaces/DOCS", "email": "a@b.c", "api_token": "t"})


def test_schema_keeps_the_page_separate_and_adds_link_edges_when_installed():
    proposal = confluence_schema_proposal()
    assert {vertex.name for vertex in proposal.vertices} == {
        "ConfluencePage",
        "Person",
        "Organization",
        "ConfluenceComment",
        "Attachment",
    }
    names = {edge.name for edge in proposal.edges}
    assert LINKS_ISSUE not in names
    assert LINKS_TICKET not in names
    authored = next(edge for edge in proposal.edges if edge.name == "authored")
    assert ("ConfluencePage", "Person") in authored.pairs
    assert ("ConfluenceComment", "Person") in authored.pairs

    linked = confluence_schema_proposal({"JiraIssue", "ZendeskTicket"})
    issue = next(edge for edge in linked.edges if edge.name == LINKS_ISSUE)
    ticket = next(edge for edge in linked.edges if edge.name == LINKS_TICKET)
    assert issue.pairs == [("ConfluencePage", "JiraIssue")]
    assert ticket.pairs == [("ConfluencePage", "ZendeskTicket")]
    assert must_remain_separate("ConfluencePage", "JiraIssue")
    assert must_remain_separate("ConfluencePage", "ZendeskTicket")
    assert not can_reuse_vertex(
        "ConfluencePage",
        {"page_id": "STRING"},
        "JiraIssue",
        {"page_id": "STRING", "issue_key": "STRING"},
    )
    assert can_reuse_vertex(
        "Person",
        {"email": "STRING", "display_name": "STRING"},
        "person",
        {"email": "STRING", "display_name": "STRING"},
    )


def test_schema_status_reports_installed_conflict_and_uninitialized():
    assert confluence_schema_status(SchemaConnection())["status"] == "installed"
    assert confluence_schema_status(SchemaConnection(with_jira=True, with_zendesk=True))["status"] == "installed"
    conflict = SchemaConnection()
    conflict.vertices["ConfluencePage"]["Attributes"][0]["AttributeType"]["Name"] = "INT"
    result = confluence_schema_status(conflict)
    assert result["status"] == "conflict"
    assert "ConfluencePage.page_id must be STRING" in result["conflicts"][0]
    missing_edge = SchemaConnection()
    missing_edge.vertices["JiraIssue"] = {
        "PrimaryId": {"AttributeName": "id"},
        "Attributes": [],
    }
    partial = confluence_schema_status(missing_edge)
    assert partial["status"] == "incomplete"
    assert LINKS_ISSUE in partial["missing"]["edges"]
    assert confluence_schema_status(SchemaConnection(drop_document=True))["status"] == "not_initialized"


def test_client_uses_basic_auth_against_the_wiki_base(monkeypatch):
    created = {}

    class RecordingClient:
        def __init__(self, **kwargs):
            created.update(kwargs)
            self.base_url = kwargs["base_url"]

        def request(self, method, path, **kwargs):
            created.setdefault("calls", []).append((method, path, kwargs))
            if path == "/rest/api/user/current":
                return Response(
                    200,
                    {
                        "accountId": "712020:abc",
                        "displayName": "Ada",
                        "email": "ada@example.com",
                    },
                )
            if path == "/api/v2/spaces" and "cursor" not in (kwargs.get("params") or {}) and not any(
                call[1].startswith("/api/v2/spaces?") for call in created["calls"][:-1]
            ):
                return Response(
                    200,
                    {
                        "results": [{"id": "1", "key": "DOCS", "name": "Docs"}],
                        "_links": {"next": "/wiki/api/v2/spaces?cursor=abc"},
                    },
                )
            if path.startswith("/api/v2/spaces"):
                return Response(200, {"results": [{"id": "2", "key": "ENG", "name": "Eng"}]})
            raise AssertionError(path)

        def close(self):
            return None

    monkeypatch.setattr("connectors.confluence.client.httpx.Client", RecordingClient)
    saved = source()
    with ConfluenceClient(saved) as client:
        account = client.current_user()
        spaces = client.spaces()
    assert created["base_url"] == "https://acme.atlassian.net/wiki"
    assert created["auth"] == ("svc@example.com", "secret")
    assert account["displayName"] == "Ada"
    assert [row["key"] for row in spaces] == ["DOCS", "ENG"]
    cql = content_cql(saved, saved.scope.updated_after)
    assert "type in (page)" in cql
    assert 'space in ("DOCS")' in cql
    assert "ORDER BY lastModified ASC" in cql


def test_connection_reports_the_current_user(monkeypatch):
    class StubClient:
        def __init__(self, source, **kwargs):
            self.source = source

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def current_user(self):
            assert self.source.connection.api_token == "secret"
            return {
                "accountId": "712020:abc",
                "displayName": "Ada",
                "email": "ada@example.com",
            }

    monkeypatch.setattr("connectors.confluence.service.ConfluenceClient", StubClient)
    tested = check_connection(source())
    assert tested["account"]["display_name"] == "Ada"
    assert tested["account"]["email"] == "ada@example.com"


def test_preview_count_uses_the_scope_and_search_total(monkeypatch):
    calls = []

    class RecordingClient:
        def __init__(self, **kwargs):
            self.base_url = kwargs["base_url"]

        def request(self, method, path, **kwargs):
            calls.append((method, path, kwargs))
            return Response(200, {"results": [{}], "size": 1, "totalSize": 42})

        def close(self):
            return None

    monkeypatch.setattr("connectors.confluence.client.httpx.Client", RecordingClient)
    saved = source()
    saved.sync.checkpoint = saved.scope.updated_after.replace(year=2026, month=9)
    assert count_content(saved) == 42
    method, path, kwargs = calls[0]
    assert (method, path) == ("GET", "/rest/api/search")
    cql = kwargs["params"]["cql"]
    assert 'space in ("DOCS")' in cql
    assert 'lastModified >= "2026-07-01 00:00"' in cql
    assert "ORDER BY" not in cql


def test_rejected_credentials_name_the_token(monkeypatch):
    class StubClient:
        def __init__(self, source, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def current_user(self):
            raise ConfluenceAPIError(401, "unauthorized")

    monkeypatch.setattr("connectors.confluence.service.ConfluenceClient", StubClient)
    with pytest.raises(ConnectorCallError, match="API token") as caught:
        check_connection(source())
    assert caught.value.status_code == 401


def test_source_ids_cannot_collide_and_the_token_is_not_stored(tmp_path):
    jira_store = JiraSourceStore(str(tmp_path))
    zendesk_store = SourceStore(load_builtin("zendesk"), str(tmp_path))
    confluence_store = ConfluenceSourceStore(str(tmp_path))
    jira_store.upsert("TestGraph", jira_source())
    zendesk_store.upsert(
        "TestGraph",
        DataSource.model_validate(
            {
                "id": "zendesk-acme",
                "type": "zendesk",
                "display_name": "Acme Zendesk",
                "connection": {
                    "subdomain": "acme",
                    "email": "agent@example.com",
                    "api_token": "secret",
                },
            }
        ),
    )
    with pytest.raises(ValueError, match="already used"):
        confluence_store.upsert("TestGraph", source(id="jira-acme"))
    confluence_store.upsert("TestGraph", source())
    document = json.loads((tmp_path / "TestGraph" / "data_sources.json").read_text())
    assert document["sources"][0]["id"] == "jira-acme"
    assert document["zendesk_sources"][0]["id"] == "zendesk-acme"
    assert document["confluence_sources"][0]["id"] == "conf-acme"
    assert "api_token" not in document["confluence_sources"][0]["connection"]
    assert confluence_store.redact(source())["connection"].get("api_token") is None


def test_storage_html_and_links_keep_a_bare_number_as_text():
    text = storage_to_markdown("<p>See GML-2186 and <a href=\"https://tigergraph.zendesk.com/agent/tickets/59326\">ticket</a>. #12 stays text.</p>")
    assert "GML-2186" in text
    assert "59326" in text
    assert issue_keys(text) == ["GML-2186"]
    assert zendesk_tickets(text) == [("tigergraph", "59326")]
    assert zendesk_tickets("zendesk #12") == []


def test_issue_keys_skip_fragments_of_longer_ids():
    text = (
        "Fixed in GML-2186, see /browse/TSE-1099. CVE-2022-1234 is a CVE id. "
        "Cluster a32fd086-90177-11423 is not a key. Branch GML-2427-Confluence is."
    )
    assert issue_keys(text) == ["GML-2186", "TSE-1099", "GML-2427"]


def test_only_keys_of_known_jira_projects_become_links():
    keys = issue_keys("GML-2186 TC-12 FROM-3 core-6017 WEST-2 SE-11")
    assert known_issue_keys(keys, {"GML", "core"}) == ["GML-2186", "CORE-6017"]
    assert known_issue_keys(keys, set()) == []


def test_sync_falls_back_to_configured_jira_projects(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "connectors.confluence.sync.get_embedding_store",
        lambda graphname=None: Embeddings(),
    )
    jira = jira_source()
    jira.scope.project_keys = ["GML"]
    JiraSourceStore(str(tmp_path)).upsert("TestGraph", jira)
    store = ConfluenceSourceStore(str(tmp_path))
    saved = store.upsert("TestGraph", source())
    saved.sync.last_tested_at = source().sync.last_tested_at

    class NoJiraAccess(PageClient):
        def jira_project_keys(self):
            raise ConfluenceAPIError(403, "no Jira access")

    graph = PageGraph()
    ConfluenceSyncService(
        "TestGraph", saved, graph, store=store, client=NoJiraAccess()
    ).run()
    assert ("JiraIssue", "jira:gml-2186:issue") in graph.present
    assert ("JiraIssue", "jira:tc-12:issue") not in graph.present


class PageGraph:
    def __init__(self):
        self.graphname = "TestGraph"
        self.present = set()
        self.attrs = {}
        self.edges = {}
        self.vertex_types = [
            "Document",
            "DocumentChunk",
            "Content",
            "ConfluencePage",
            "ConfluenceComment",
            "Person",
            "Organization",
            "Attachment",
            "JiraIssue",
            "ZendeskTicket",
        ]
        self.edge_types = ["CONTAINS_ENTITY", "HAS_CHILD", "HAS_CONTENT", "links_issue", "links_ticket", "authored", "edited", "owned", "member"]

    def getVertexTypes(self):
        return self.vertex_types

    def getVertexType(self, name):
        proposal = confluence_schema_proposal({"JiraIssue", "ZendeskTicket"})
        vertex = next((item for item in proposal.vertices if item.name == name), None)
        attributes = [] if vertex is None else [attribute.name for attribute in vertex.attributes]
        if name == "JiraIssue":
            attributes = ["issue_key"]
        if name == "ZendeskTicket":
            attributes = ["ticket_id"]
        return {
            "PrimaryId": {"AttributeName": "id"},
            "Attributes": [
                {"AttributeName": attribute, "AttributeType": {"Name": "STRING"}}
                for attribute in attributes
            ],
        }

    def getEdgeTypes(self):
        return self.edge_types

    def getEdgeType(self, name):
        pairs = {
            "authored": [("ConfluencePage", "Person"), ("ConfluenceComment", "Person")],
            "edited": [("ConfluencePage", "Person")],
            "owned": [("ConfluencePage", "Person")],
            "member": [("Organization", "Person")],
            "links_issue": [("ConfluencePage", "JiraIssue")],
            "links_ticket": [("ConfluencePage", "ZendeskTicket")],
            "CONTAINS_ENTITY": [("DocumentChunk", "ConfluencePage"), ("Document", "ConfluencePage"), ("DocumentChunk", "ConfluenceComment"), ("Document", "ConfluenceComment")],
            "HAS_CHILD": [("Document", "DocumentChunk")],
            "HAS_CONTENT": [("DocumentChunk", "Content")],
        }.get(name, [])
        return {
            "IsDirected": True,
            "Attributes": [],
            "FromVertexTypeName": pairs[0][0] if pairs else "*",
            "ToVertexTypeName": pairs[0][1] if pairs else "*",
            "EdgePairs": [{"From": source, "To": target} for source, target in pairs],
        }

    def getVerticesById(self, vertex_type, ids):
        return [
            {"v_id": vertex_id, "attributes": self.attrs.get((vertex_type, vertex_id), {})}
            for vertex_id in ids
            if (vertex_type, vertex_id) in self.present
        ]

    restppUrl = "http://tigergraph:14240/restpp"

    def _req(self, method, url, skipCheck=False, resKey="results", **_kwargs):
        # TigerGraph's REST read of one vertex, as connectors.stored sends it.
        from urllib.parse import parse_qs, unquote, urlparse

        parts = urlparse(url)
        vertex_type, vertex_id = (unquote(p) for p in parts.path.split("/vertices/", 1)[1].split("/", 1))
        select = parse_qs(parts.query, keep_blank_values=True).get("select", [""])[0]
        rows = self.getVerticesById(vertex_type, [vertex_id])
        if not rows:
            return {"error": True, "code": "601", "message": "not a valid vertex id"}
        return {"error": False, "results": [
            {"v_id": row["v_id"],
             "attributes": {select: row["attributes"].get(select)} if select else {}}
            for row in rows
        ]}

    def upsertData(self, payload):
        data = json.loads(payload)
        for vertex_type, items in data.get("vertices", {}).items():
            for vertex_id, attributes in items.items():
                self.present.add((vertex_type, vertex_id))
                stored = self.attrs.setdefault((vertex_type, vertex_id), {})
                for name, value in attributes.items():
                    stored[name] = value.get("value") if isinstance(value, dict) else value
        return {}

    def delEdges(self, vertex_type, vertex_id, edge_type):
        self.edges.pop((vertex_type, vertex_id, edge_type), None)

    def upsertVertex(self, vertex_type, vertex_id, attributes=None):
        self.present.add((vertex_type, vertex_id))
        self.attrs.setdefault((vertex_type, vertex_id), {}).update(attributes or {})


class PageClient:
    def __init__(self):
        self.closed = False

    def search(self, cql):
        yield {"id": "65541", "type": "page"}

    def commented_content(self, cql):
        return []

    def content(self, page_id, content_type):
        return {
            "id": page_id,
            "status": "current",
            "title": "Backup runbook",
            "spaceId": "131073",
            "parentId": "65540",
            "authorId": "712020:abc",
            "ownerId": "712020:def",
            "createdAt": "2026-07-01T00:00:00.000Z",
            "version": {"number": 4, "authorId": "712020:def", "createdAt": "2026-10-02T00:00:00.000Z"},
            "body": {"storage": {"value": "<p>See GML-2186 and https://tigergraph.zendesk.com/agent/tickets/59326. Steps TC-12 and FROM-3 are test ids.</p>"}},
        }

    def footer_comments(self, page_id, content_type="page"):
        return [{
            "id": "9001",
            "version": {"authorId": "712020:abc", "createdAt": "2026-10-03T00:00:00.000Z"},
            "body": {"storage": {"value": "<p>Updated the pause step.</p>"}},
        }]

    def inline_comments(self, page_id, content_type="page"):
        return []

    def labels(self, page_id, content_type="page"):
        return [{"name": "runbook"}]

    def attachments(self, page_id, content_type="page"):
        return [{"id": "att77", "title": "pause.png", "downloadLink": "/download/att77"}]

    def space(self, space_id):
        return {"id": space_id, "key": "DOCS", "name": "Docs"}

    def jira_project_keys(self):
        return {"GML", "TSE"}

    def users(self, account_ids):
        return [
            {"accountId": "712020:abc", "displayName": "Ada", "email": "ada@example.com"},
            {"accountId": "712020:def", "displayName": "Bea", "email": "bea@tigergraph.com"},
        ]

    def close(self):
        self.closed = True


class Embeddings:
    def __init__(self):
        self.added = []

    async def aadd_embeddings(self, texts, metadatas):
        self.added.append(texts)


def test_sync_writes_the_page_links_and_checkpoint(tmp_path, monkeypatch):
    embeddings = Embeddings()
    monkeypatch.setattr(
        "connectors.confluence.sync.get_embedding_store",
        lambda graphname=None: embeddings,
    )
    store = ConfluenceSourceStore(str(tmp_path))
    saved = store.upsert("TestGraph", source())
    saved.sync.last_tested_at = source().sync.last_tested_at
    graph = PageGraph()
    graph.present.add(("Organization", "organization:tigergraph.com"))
    graph.attrs[("Organization", "organization:tigergraph.com")] = {"domain": "tigergraph.com", "name": "TigerGraph"}
    result = ConfluenceSyncService(
        "TestGraph", saved, graph, store=store, client=PageClient()
    ).run()
    page_id = "confluence:acme.atlassian.net:page:65541"
    assert ( "ConfluencePage", page_id) in graph.present
    assert graph.attrs[("ConfluencePage", page_id)]["title"] == "Backup runbook"
    assert ("JiraIssue", "jira:gml-2186:issue") in graph.present
    assert graph.attrs[("JiraIssue", "jira:gml-2186:issue")]["issue_key"] == "GML-2186"
    assert "summary" not in graph.attrs[("JiraIssue", "jira:gml-2186:issue")]
    assert ("JiraIssue", "jira:tc-12:issue") not in graph.present
    assert ("JiraIssue", "jira:from-3:issue") not in graph.present
    assert ("ZendeskTicket", "zendesk:tigergraph:ticket:59326") in graph.present
    assert ("Person", "person:ada@example.com") in graph.present
    assert result["last_content_id"] == "65541"
    assert store.get("TestGraph", "conf-acme").sync.checkpoint is not None
    assert embeddings.added


def test_sync_refuses_a_disabled_source_and_a_missing_schema(tmp_path):
    store = ConfluenceSourceStore(str(tmp_path))
    saved = store.upsert("TestGraph", source())
    saved.enabled = False
    with pytest.raises(RuntimeError, match="disabled"):
        ConfluenceSyncService("TestGraph", saved, PageGraph(), store=store, client=PageClient()).run()
    saved.enabled = True
    empty = PageGraph()
    empty.vertex_types = []
    with pytest.raises(RuntimeError, match="not installed"):
        ConfluenceSyncService("TestGraph", saved, empty, store=store, client=PageClient()).run()


def test_confluence_question_selects_page_guidance():
    guidance = guidance_for("Summarize the Confluence page about backups", "answer")
    assert "links_issue" in guidance
    assert "not on the page" in guidance
    assert allows_type("ConfluencePage", {"confluence"})
    assert allows_type("JiraIssue", {"confluence"})
    mapped = ConfluenceMapper(source()).map_page(
        {
            "id": "1",
            "title": "Notes",
            "status": "current",
            "body": {"storage": {"value": "<p>Hello</p>"}},
            "version": {"number": 1, "createdAt": "2026-10-02T00:00:00.000Z"},
        },
        content_type="page",
        comments=[],
        labels=[],
        attachments=[],
        users={},
        space_key="DOCS",
        space_name="Docs",
    )
    assert mapped.vertex_id == "confluence:acme.atlassian.net:page:1"
    assert mapped.vertices[0].attributes["body"] == "Hello"


def test_comment_cql_finds_changed_comments_in_the_scope():
    from datetime import datetime, timezone

    from connectors.confluence.client import comment_cql

    configured = source()
    configured.scope.space_keys = ["DOCS"]
    cql = comment_cql(configured, datetime(2026, 10, 5, 8, 30, tzinfo=timezone.utc))
    assert cql == (
        'type = comment AND space in ("DOCS") AND lastModified >= "2026-10-05 08:30"'
        " ORDER BY lastModified ASC"
    )


class CommentedPageClient(PageClient):
    """The page itself is unchanged; only a new footer comment was added."""

    def __init__(self, comments):
        super().__init__()
        self.comments = comments
        self.comment_queries = []

    def search(self, cql):
        return iter(())

    def commented_content(self, cql):
        self.comment_queries.append(cql)
        return [("65541", "page"), ("65541", "page"), ("777", "attachment")]

    def footer_comments(self, page_id, content_type="page"):
        return self.comments


def test_new_comment_on_an_unedited_page_is_ingested(tmp_path, monkeypatch):
    embeddings = Embeddings()
    monkeypatch.setattr(
        "connectors.confluence.sync.get_embedding_store",
        lambda graphname=None: embeddings,
    )
    store = ConfluenceSourceStore(str(tmp_path))
    saved = store.upsert("TestGraph", source())
    saved.sync.last_tested_at = source().sync.last_tested_at
    graph = PageGraph()
    ConfluenceSyncService("TestGraph", saved, graph, store=store, client=PageClient()).run()
    saved = store.get("TestGraph", "conf-acme")
    checkpoint = saved.sync.checkpoint
    before = len(embeddings.added)
    old = PageClient().footer_comments("65541")
    new = {
        "id": "9002",
        "version": {"authorId": "712020:abc", "createdAt": "2026-10-06T00:00:00.000Z"},
        "body": {"storage": {"value": "<p>Pause step fails on 4.2.</p>"}},
    }
    client = CommentedPageClient(old + [new])
    result = ConfluenceSyncService("TestGraph", saved, graph, store=store, client=client).run()
    assert len(client.comment_queries) == 1
    assert result["pages_written"] == 1
    texts = json.dumps(embeddings.added[before:])
    assert "Pause step fails" in texts
    # Only the new comment is embedded: not the unchanged page body or the
    # comment that was already there.
    assert "Backup runbook" not in texts
    assert "Updated the pause step" not in texts
    # The comment search does not move the page checkpoint.
    assert store.get("TestGraph", "conf-acme").sync.checkpoint == checkpoint


def test_page_stored_with_the_old_hash_is_not_embedded_again(tmp_path, monkeypatch):
    from connectors.confluence.mapper import _hash

    embeddings = Embeddings()
    monkeypatch.setattr(
        "connectors.confluence.sync.get_embedding_store",
        lambda graphname=None: embeddings,
    )
    store = ConfluenceSourceStore(str(tmp_path))
    saved = store.upsert("TestGraph", source())
    saved.sync.last_tested_at = source().sync.last_tested_at
    graph = PageGraph()
    ConfluenceSyncService("TestGraph", saved, graph, store=store, client=PageClient()).run()
    page = ("ConfluencePage", "confluence:acme.atlassian.net:page:65541")
    attrs = graph.attrs[page]
    # Ingests before this change stored a page hash that also covered the
    # comment bodies.
    attrs["content_hash"] = _hash(
        attrs["title"], attrs["body"], attrs["status"], attrs["labels"],
        "Updated the pause step.",
    )
    before = len(embeddings.added)
    saved = store.get("TestGraph", "conf-acme")
    saved.sync.checkpoint = None
    ConfluenceSyncService("TestGraph", saved, graph, store=store, client=PageClient()).run()
    assert embeddings.added[before:] == []
    # The stored hash moves to the new form.
    assert graph.attrs[page]["content_hash"] == _hash(
        attrs["title"], attrs["body"], attrs["status"], attrs["labels"]
    )


def test_old_hash_page_with_a_new_comment_embeds_only_that_comment(tmp_path, monkeypatch):
    from connectors.confluence.mapper import _hash

    embeddings = Embeddings()
    monkeypatch.setattr(
        "connectors.confluence.sync.get_embedding_store",
        lambda graphname=None: embeddings,
    )
    store = ConfluenceSourceStore(str(tmp_path))
    saved = store.upsert("TestGraph", source())
    saved.sync.last_tested_at = source().sync.last_tested_at
    graph = PageGraph()
    ConfluenceSyncService("TestGraph", saved, graph, store=store, client=PageClient()).run()
    page = ("ConfluencePage", "confluence:acme.atlassian.net:page:65541")
    attrs = graph.attrs[page]
    # The hash an earlier ingest stored: page parts plus its one comment.
    attrs["content_hash"] = _hash(
        attrs["title"], attrs["body"], attrs["status"], attrs["labels"],
        "Updated the pause step.",
    )
    before = len(embeddings.added)
    saved = store.get("TestGraph", "conf-acme")
    old = PageClient().footer_comments("65541")
    new = {
        "id": "9002",
        "version": {"authorId": "712020:abc", "createdAt": "2026-10-06T00:00:00.000Z"},
        "body": {"storage": {"value": "<p>Pause step fails on 4.2.</p>"}},
    }
    client = CommentedPageClient(old + [new])
    ConfluenceSyncService("TestGraph", saved, graph, store=store, client=client).run()
    texts = json.dumps(embeddings.added[before:])
    assert "Pause step fails" in texts
    assert "Backup runbook" not in texts
    assert "Updated the pause step" not in texts
