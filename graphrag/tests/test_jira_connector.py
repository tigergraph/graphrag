from __future__ import annotations

import json
from datetime import date, datetime, timezone

import httpx
import pytest

from connectors.jira.adf import adf_to_markdown
from connectors.jira.client import JiraCloudClient
from connectors.jira.config import JiraDataSource
from connectors.jira.mapper import JiraIssueMapper
from connectors.jira.schema import (
    ASSIGNED_TO_EDGE,
    AUTHORED_EDGE,
    CHANGED_EDGE,
    PART_OF_EDGE,
    RELATES_TO_EDGE,
    REPORTED_EDGE,
    jira_schema_proposal,
    jira_schema_status,
)
from connectors.jira.state import JiraSourceStore
from connectors.jira.sync import JiraSyncService


def test_sync_state_records_public_run_id_without_argument_collision():
    from routers import data_sources

    run_id = "test-run-id"
    try:
        data_sources._set_sync_state(
            run_id,
            run_id=run_id,
            status="queued",
        )
        assert data_sources._sync_state[run_id] == {
            "run_id": run_id,
            "status": "queued",
        }
    finally:
        with data_sources._sync_state_lock:
            data_sources._sync_state.pop(run_id, None)


def test_schema_status_keeps_a_running_install_visible_after_the_request_drops(monkeypatch):
    from routers import data_sources

    graph = "InstallStateTest"
    data_sources._install_state.pop(graph, None)
    monkeypatch.setattr(
        data_sources,
        "jira_schema_status",
        lambda conn: {"status": "not_installed", "missing": {}, "conflicts": []},
    )
    monkeypatch.setattr(data_sources, "get_current_operation", lambda graphname: None)
    data_sources._set_install_state(graph, status="running", error=None)
    try:
        payload = data_sources._schema_status_payload(object(), graph)
        assert payload["status"] == "not_installed"
        assert payload["install"]["status"] == "running"
    finally:
        data_sources._install_state.pop(graph, None)


def test_zendesk_schema_install_state_stays_off_the_jira_status(monkeypatch):
    from routers import data_sources

    graph = "InstallStateTest"
    data_sources._install_state.pop(graph, None)
    monkeypatch.setattr(
        data_sources,
        "jira_schema_status",
        lambda conn: {"status": "installed", "missing": {}, "conflicts": []},
    )
    monkeypatch.setattr(data_sources, "get_current_operation", lambda graphname: None)
    data_sources._set_install_state(
        graph,
        operation="install_zendesk_schema",
        status="running",
        error=None,
    )
    try:
        payload = data_sources._schema_status_payload(object(), graph)
        assert payload["install"] is None
        assert data_sources._visible_install(graph, "install_zendesk_schema")["status"] == "running"
    finally:
        data_sources._install_state.pop(graph, None)


def source(**overrides) -> JiraDataSource:
    payload = {
        "id": "jira-acme",
        "display_name": "Acme Jira",
        "connection": {
            "site_url": "https://acme.atlassian.net/",
            "email": "svc@example.com",
            "api_token": "secret",
        },
        "scope": {
            "project_keys": ["pay"],
            "include_comments": True,
        },
    }
    payload.update(overrides)
    return JiraDataSource.model_validate(payload)


def test_source_config_normalizes_url_and_projects():
    config = source()
    assert config.connection.site_url == "https://acme.atlassian.net"
    assert config.scope.project_keys == ["PAY"]


def test_store_rejects_atlassian_service_url(tmp_path):
    store = JiraSourceStore(str(tmp_path))
    with pytest.raises(ValueError, match="Jira tenant URL"):
        store.upsert(
            "TestGraph",
            source(
                connection={
                    "site_url": "https://graphql.atlassian.net",
                    "email": "svc@example.com",
                    "api_token": "secret",
                }
            ),
        )


def test_source_config_allows_connection_draft_without_scope():
    config = source(scope={"project_keys": []})
    assert config.scope.project_keys == []


def test_adf_to_markdown_preserves_structure_and_links():
    adf = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "heading",
                "attrs": {"level": 2},
                "content": [{"type": "text", "text": "Decision"}],
            },
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "Use "},
                    {
                        "type": "text",
                        "text": "GraphRAG",
                        "marks": [
                            {"type": "strong"},
                            {
                                "type": "link",
                                "attrs": {"href": "https://example.com"},
                            },
                        ],
                    },
                ],
            },
        ],
    }
    markdown = adf_to_markdown(adf)
    assert "## Decision" in markdown
    assert "[**GraphRAG**](https://example.com)" in markdown


def test_enhanced_search_uses_next_page_token_and_completes_comments():
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/search/jql"):
            body = json.loads(request.content)
            if body.get("nextPageToken") == "page-2":
                return httpx.Response(200, json={"issues": [{"id": "2", "fields": {}}]})
            return httpx.Response(
                200,
                json={
                    "issues": [
                        {
                            "id": "1",
                            "fields": {
                                "comment": {
                                    "total": 2,
                                    "comments": [{"id": "10"}],
                                }
                            },
                        }
                    ],
                    "nextPageToken": "page-2",
                },
            )
        if request.url.path.endswith("/issue/1/comment"):
            return httpx.Response(
                200,
                json={"total": 2, "comments": [{"id": "11"}]},
            )
        raise AssertionError(f"unexpected request: {request.url}")

    http_client = httpx.Client(
        base_url="https://acme.atlassian.net",
        transport=httpx.MockTransport(handler),
    )
    issues = list(JiraCloudClient(source(), client=http_client).iter_issues())
    assert [issue["id"] for issue in issues] == ["1", "2"]
    assert len(issues[0]["fields"]["comment"]["comments"]) == 2
    search_bodies = [
        json.loads(request.content)
        for request in requests
        if request.url.path.endswith("/search/jql")
    ]
    assert search_bodies[1]["nextPageToken"] == "page-2"
    assert "/rest/api/3/search/jql" in str(requests[0].url)


def test_project_loads_one_project_by_key():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/rest/api/3/project/PAY"
        return httpx.Response(
            200,
            json={"id": "10001", "key": "PAY", "name": "Payments"},
        )

    http_client = httpx.Client(
        base_url="https://acme.atlassian.net",
        transport=httpx.MockTransport(handler),
    )
    project = JiraCloudClient(source(), client=http_client).project("PAY")
    assert project == {"id": "10001", "key": "PAY", "name": "Payments"}


def test_project_endpoint_loads_only_requested_project(monkeypatch):
    from routers import data_sources

    configured = source(
        sync={"last_tested_at": datetime.now(timezone.utc)}
    )

    class Client:
        def __init__(self, jira_source):
            assert jira_source == configured

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def project(self, project_key):
            assert project_key == "PAY"
            return {"id": "10001", "key": "PAY", "name": "Payments"}

    monkeypatch.setattr(data_sources, "_require_access", lambda *args: None)
    monkeypatch.setattr(
        data_sources, "_source_or_404", lambda *args: configured
    )
    monkeypatch.setattr(data_sources, "JiraCloudClient", Client)

    result = data_sources.list_jira_projects(
        "TestGraph",
        "jira-acme",
        auth=(["TestGraph"], object()),
        project_key=" pay ",
    )
    assert result == {
        "projects": [{"id": "10001", "key": "PAY", "name": "Payments"}]
    }


def test_search_applies_structured_scope_filters():
    request_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"issues": []})

    configured = source(
        scope={
            "project_keys": ["PAY"],
            "created_after": "2026-01-01",
            "updated_after": "2026-06-01",
            "status_categories": ["new", "indeterminate"],
            "include_comments": True,
        }
    )
    http_client = httpx.Client(
        base_url="https://acme.atlassian.net",
        transport=httpx.MockTransport(handler),
    )
    assert list(
        JiraCloudClient(configured, client=http_client).iter_issues()
    ) == []
    assert request_bodies[0]["jql"] == (
        'project in (PAY) AND created >= "2026-01-01" '
        'AND updated >= "2026-06-01" '
        'AND statusCategory in ("To Do", "In Progress") '
        "ORDER BY updated ASC, key ASC"
    )


def test_approximate_count_uses_scope_without_ordering():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rest/api/3/search/approximate-count"
        body = json.loads(request.content)
        assert body["jql"] == (
            'project in (PAY) AND created >= "2026-01-01" '
            'AND statusCategory in ("To Do", "In Progress")'
        )
        assert "ORDER BY" not in body["jql"]
        return httpx.Response(200, json={"count": 42})

    configured = source(
        scope={
            "project_keys": ["PAY"],
            "created_after": "2026-01-01",
            "status_categories": ["new", "indeterminate"],
        }
    )
    http_client = httpx.Client(
        base_url="https://acme.atlassian.net",
        transport=httpx.MockTransport(handler),
    )
    assert (
        JiraCloudClient(
            configured,
            client=http_client,
        ).approximate_issue_count()
        == 42
    )


def test_existing_hash_lookup_treats_new_issue_ids_as_missing(tmp_path):
    new_id = "jira:cloud-1:issue:100"
    existing_id = "jira:cloud-1:issue:existing"

    class Connection:
        def runInterpretedQuery(self, query):
            assert "JiraIssue" in query
            return [
                {
                    "res": [
                        {
                            "v_id": existing_id,
                            "attributes": {
                                "res.content_hash": "existing-hash",
                            },
                        }
                    ]
                }
            ]

    service = JiraSyncService(
        "TestGraph",
        source(),
        Connection(),
        store=JiraSourceStore(str(tmp_path)),
        client=object(),
    )
    assert service._existing_hashes([new_id, existing_id]) == {
        existing_id: "existing-hash"
    }


def test_comment_reconciliation_deletes_only_removed_comments(
    tmp_path,
    monkeypatch,
):
    issue = {
        "id": "10422",
        "key": "PAY-123",
        "fields": {
            "summary": "Login timeout",
            "project": {"id": "10001", "key": "PAY", "name": "Payments"},
            "comment": {
                "comments": [
                    {
                        "id": "9001",
                        "author": {
                            "accountId": "ada",
                            "displayName": "Ada",
                        },
                        "created": "2026-09-18T11:02:00.000+0000",
                        "body": "Keep this comment.",
                    }
                ]
            },
        },
    }
    mapped = JiraIssueMapper(source()).map(issue)
    current_id = mapped.comments[0].comment_vertex_id
    stale_id = "jira:comment:9002"

    class Connection:
        def getVertices(self, vertex_type, where="", select="", limit=0):
            assert vertex_type == "JiraComment"
            assert "PAY-123" in where
            return [{"v_id": current_id}, {"v_id": stale_id}]

    service = JiraSyncService(
        "TestGraph",
        source(),
        Connection(),
        store=JiraSourceStore(str(tmp_path)),
        client=object(),
    )
    deleted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        service,
        "_delete_comment",
        lambda issue_id, comment_id: deleted.append(
            (issue_id, comment_id)
        ),
    )
    hashes = {current_id: "current", stale_id: "stale"}

    assert service._reconcile_issue_comments(mapped, hashes) == 1
    assert deleted == [(mapped.issue_vertex_id, stale_id)]
    assert hashes == {current_id: "current"}


def test_sync_keeps_checkpoint_when_a_page_batch_is_interrupted(
    tmp_path,
    monkeypatch,
):
    from connectors.jira import sync as sync_module

    store = JiraSourceStore(str(tmp_path))
    configured = store.upsert("TestGraph", source())
    issue = {
        "id": "10422",
        "key": "PAY-123",
        "fields": {
            "summary": "Login timeout",
            "project": {"id": "10001", "key": "PAY", "name": "Payments"},
            "updated": "2026-09-20T14:03:00.000+0000",
        },
    }

    class Client:
        def cloud_id(self):
            return "cloud-1"

        def iter_issue_pages(self):
            yield [issue]
            raise RuntimeError("simulated shutdown")

    class Connection:
        def getVertices(self, vertex_type, select=""):
            assert vertex_type == "Document"
            assert select == "id"
            return []

        def runInterpretedQuery(self, query):
            assert "JiraIssue" in query or "JiraComment" in query
            return [{"res": []}]

    monkeypatch.setattr(
        sync_module,
        "jira_schema_status",
        lambda *args: {"status": "installed"},
    )
    service = JiraSyncService(
        "TestGraph",
        configured,
        Connection(),
        store=store,
        client=Client(),
    )
    monkeypatch.setattr(
        service,
        "_upsert_issue_records",
        lambda *args: ([], [], 0),
    )

    with pytest.raises(RuntimeError, match="simulated shutdown"):
        service.run()

    stored = store.get("TestGraph", "jira-acme")
    assert stored.sync.checkpoint is None
    assert stored.sync.last_completed_at is None
    assert stored.sync.last_error == "simulated shutdown"
    assert stored.sync.failed_issue_keys == ["PAY-123"]


def test_resume_writes_failed_tickets_and_skips_ingested_ones(
    tmp_path,
    monkeypatch,
):
    from connectors.jira import sync as sync_module

    store = JiraSourceStore(str(tmp_path))
    configured = store.upsert("TestGraph", source())
    configured.sync.last_error = "simulated shutdown"
    configured.sync.failed_issue_keys = ["PAY-1", "PAY-2"]
    store.update_runtime_state("TestGraph", configured)
    seen: dict = {"by_keys": None, "written": []}

    def issue(issue_id: str, key: str, updated: str) -> dict:
        return {
            "id": issue_id,
            "key": key,
            "fields": {
                "summary": key,
                "project": {"id": "1", "key": "PAY", "name": "Payments"},
                "updated": updated,
            },
        }

    class Client:
        def iter_issues_by_keys(self, keys):
            seen["by_keys"] = set(keys)
            yield [issue("1", "PAY-1", "2024-01-02T00:00:00.000+0000")]

        def iter_issue_pages(self):
            yield [issue("2", "PAY-2", "2024-01-03T00:00:00.000+0000")]
            yield [issue("3", "PAY-3", "2024-01-04T00:00:00.000+0000")]

    class Connection:
        def getVertices(self, vertex_type, select="", where="", limit=0):
            return []

        def runInterpretedQuery(self, query):
            if "JiraIssue" in query:
                return [
                    {
                        "res": [
                            {
                                "v_id": "jira:pay-2:issue",
                                "attributes": {"res.content_hash": "already"},
                            }
                        ]
                    }
                ]
            return [{"res": []}]

    monkeypatch.setattr(
        sync_module,
        "jira_schema_status",
        lambda *args: {"status": "installed"},
    )
    monkeypatch.setattr(
        sync_module,
        "embedding_coverage",
        lambda *args: {"total": 1, "missing": 0},
    )
    service = JiraSyncService(
        "TestGraph",
        store.get("TestGraph", "jira-acme"),
        Connection(),
        store=store,
        client=Client(),
    )

    def record_upsert(mapped, hashes, _comment_hashes):
        seen["written"].extend(item.issue_vertex_id for item in mapped)
        for item in mapped:
            hashes[item.issue_vertex_id] = item.content_hash
        return [], [], 0

    monkeypatch.setattr(service, "_upsert_issue_records", record_upsert)

    result = service.run(resume=True)

    assert result["status"] == "completed"
    assert seen["by_keys"] == {"PAY-1"}
    assert seen["written"] == ["jira:pay-1:issue", "jira:pay-3:issue"]
    stored = store.get("TestGraph", "jira-acme")
    assert stored.sync.last_error is None
    assert stored.sync.failed_issue_keys == []


def test_recovery_ignores_link_stubs_and_does_not_move_checkpoint(
    tmp_path,
    monkeypatch,
):
    from connectors.jira import sync as sync_module

    store = JiraSourceStore(str(tmp_path))
    configured = store.upsert("TestGraph", source())
    configured.sync.checkpoint = None
    store.update_runtime_state("TestGraph", configured)
    recovered: dict = {}

    class Client:
        def iter_issues_by_keys(self, keys):
            recovered["keys"] = set(keys)
            yield [
                {
                    "id": "1",
                    "key": "OLD-1",
                    "fields": {
                        "summary": "Already started",
                        "project": {"id": "1", "key": "PAY", "name": "Payments"},
                        "status": {"name": "Done"},
                        "updated": "2099-01-01T00:00:00.000+0000",
                    },
                }
            ]

        def iter_issue_pages(self):
            yield [
                {
                    "id": "2",
                    "key": "GLE-10",
                    "fields": {
                        "summary": "New project ticket",
                        "project": {"id": "2", "key": "GLE", "name": "GLE"},
                        "updated": "2024-01-01T00:00:00.000+0000",
                    },
                }
            ]

    class Connection:
        def getVertices(self, vertex_type, select="", where="", limit=0):
            if vertex_type == "Document":
                return []
            if vertex_type == "JiraIssue":
                return [
                    {
                        "v_id": "jira:gle-stub:issue",
                        "attributes": {
                            "content_hash": "",
                            "status": "",
                            "updated": "1970-01-01 00:00:00",
                        },
                    },
                    {
                        "v_id": "jira:old-1:issue",
                        "attributes": {
                            "content_hash": "",
                            "status": "Done",
                            "updated": "2099-01-01 00:00:00",
                        },
                    },
                ]
            if vertex_type == "JiraComment":
                return [
                    {
                        "v_id": "jira:comment:parent",
                        "attributes": {"content_hash": "", "body": "", "created": ""},
                    },
                    {
                        "v_id": "jira:comment:real",
                        "attributes": {
                            "content_hash": "",
                            "body": "A real comment that was not embedded.",
                            "created": "2024-02-01 00:00:00",
                            "issue_key": "PAY-9",
                        },
                    },
                ]
            return []

        def getEdges(self, vertex_type, vertex_id, edge_type):
            if vertex_id == "jira:comment:real":
                return [{"to_id": "jira:pay-9:issue"}]
            return []

        def runInterpretedQuery(self, query):
            return [{"res": []}]

    monkeypatch.setattr(
        sync_module,
        "jira_schema_status",
        lambda *args: {"status": "installed"},
    )
    monkeypatch.setattr(
        sync_module,
        "embedding_coverage",
        lambda *args: {"total": 1, "missing": 0},
    )
    service = JiraSyncService(
        "TestGraph",
        store.get("TestGraph", "jira-acme"),
        Connection(),
        store=store,
        client=Client(),
    )
    monkeypatch.setattr(
        service,
        "_upsert_issue_records",
        lambda *args: ([], [], 0),
    )

    result = service.run()

    assert recovered["keys"] == {"OLD-1", "PAY-9"}
    assert result["status"] == "completed"
    stored = store.get("TestGraph", "jira-acme")
    assert stored.sync.checkpoint == datetime(2024, 1, 1, tzinfo=timezone.utc)


def test_sync_requires_rebuild_when_existing_chunks_lack_embeddings(
    tmp_path,
    monkeypatch,
):
    from connectors.jira import sync as sync_module

    store = JiraSourceStore(str(tmp_path))
    configured = store.upsert("TestGraph", source())

    class Client:
        def cloud_id(self):
            return "cloud-1"

        def iter_issue_pages(self):
            return iter(())

    class Connection:
        def getVertices(self, vertex_type, select=""):
            return []

        def runInterpretedQuery(self, query):
            return [{"res": []}]

    monkeypatch.setattr(
        sync_module,
        "jira_schema_status",
        lambda *args: {"status": "installed"},
    )
    monkeypatch.setattr(
        sync_module,
        "embedding_coverage",
        lambda *args: {"total": 12, "missing": 3},
    )

    result = JiraSyncService(
        "TestGraph",
        configured,
        Connection(),
        store=store,
        client=Client(),
    ).run()

    assert result["documents_loaded"] == 0
    assert result["missing_chunk_embeddings"] == 3
    assert result["rebuild_required"] is True


def test_mapper_writes_small_schema_and_searchable_document():
    issue = {
        "id": "10422",
        "key": "PAY-123",
        "fields": {
            "summary": "Login timeout",
            "project": {"id": "10001", "key": "PAY", "name": "Payments"},
            "issuetype": {"name": "Bug"},
            "status": {
                "name": "In Progress",
                "statusCategory": {"key": "indeterminate"},
            },
            "priority": {"name": "High"},
            "assignee": {"accountId": "ada", "displayName": "Ada"},
            "reporter": {
                "accountId": "grace",
                "displayName": "Grace",
                "emailAddress": "Grace@Example.com",
            },
            "duedate": "2026-10-15",
            "fixVersions": [
                {"name": "4.2.0", "releaseDate": "2026-10-01"},
            ],
            "customfield_10020": {"value": "Payments"},
            "attachment": [
                {
                    "id": "77",
                    "filename": "trace.txt",
                    "content": "https://example.test/trace.txt",
                }
            ],
            "created": "2026-09-01T10:00:00.000+0000",
            "updated": "2026-09-20T14:03:00.000+0000",
            "description": {
                "type": "doc",
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"type": "text", "text": "Timeout at checkout"}],
                    }
                ],
            },
            "comment": {
                "comments": [
                    {
                        "id": "9001",
                        "author": {
                            "accountId": "ada",
                            "displayName": "Ada",
                        },
                        "created": "2026-09-18T11:02:00.000+0000",
                        "body": "Increase the gateway timeout.",
                    },
                    {
                        "id": "9002",
                        "parentId": "9001",
                        "author": {
                            "accountId": "grace",
                            "displayName": "Grace",
                        },
                        "created": "2026-09-18T12:02:00.000+0000",
                        "body": "The timeout was increased.",
                    }
                ]
            },
            "issuelinks": [],
        },
    }
    mapped = JiraIssueMapper(source()).map(issue)
    assert {vertex.vertex_type for vertex in mapped.vertices} == {
        "Attachment",
        "JiraComment",
        "JiraIssue",
        "Person",
    }
    assert {edge.edge_type for edge in mapped.edges} == {
        ASSIGNED_TO_EDGE,
        REPORTED_EDGE,
        AUTHORED_EDGE,
    }
    assert not any(edge.edge_type == "part_of" for edge in mapped.edges)
    fact_text = "\n".join(fact.chunk.text for fact in mapped.facts)
    description_text = mapped.facts[0].chunk.text
    issue_vertex = next(
        vertex
        for vertex in mapped.vertices
        if vertex.vertex_type == "JiraIssue"
        and vertex.attributes.get("issue_key") == "PAY-123"
    )
    assert fact_text.startswith("Issue: PAY-123")
    assert "Summary: Login timeout" in description_text
    assert "Timeout at checkout" in description_text
    assert issue_vertex.attributes["description"] == "Timeout at checkout"
    assert issue_vertex.attributes["status"] == "In Progress"
    assert issue_vertex.attributes["project_key"] == "PAY"
    assert issue_vertex.attributes["project_name"] == "Payments"
    assert issue_vertex.attributes["due"] == "2026-10-15 00:00:00"
    assert issue_vertex.attributes["fix_versions"] == "4.2.0 (release 2026-10-01)"
    assert "customfield_10020: Payments" in issue_vertex.attributes["custom_fields"]
    reporter = next(
        edge for edge in mapped.edges if edge.edge_type == REPORTED_EDGE
    )
    assert reporter.target_id == "person:grace@example.com"
    attachment = next(
        vertex
        for vertex in mapped.vertices
        if vertex.vertex_type == "Attachment"
    )
    assert attachment.attributes["file_name"] == "trace.txt"
    assert attachment.attributes["parent_id"] == "PAY-123"
    assert issue_vertex.attributes["created"] == "2026-09-01 10:00:00"
    assert issue_vertex.attributes["updated"] == "2026-09-20 14:03:00"
    assert "Created:" not in fact_text
    assert "Assignee:" not in fact_text
    assert "Reporter:" not in fact_text
    assert "Project:" not in fact_text
    assert "Login timeout" in fact_text
    assert "Increase the gateway timeout." not in fact_text
    assert "1970" not in fact_text
    assert "Fix Versions" not in fact_text
    comment_vertex = next(
        vertex
        for vertex in mapped.vertices
        if vertex.vertex_type == "JiraComment"
        and vertex.attributes.get("comment_id") == "9001"
    )
    assert comment_vertex.attributes["body"] == "Increase the gateway timeout."
    assert len(mapped.comments) == 2
    assert len(mapped.comments[0].chunks) == 1
    assert mapped.comments[0].chunks[0].chunk_id.startswith(
        "jira:comment:9001:chunk:0:"
    )
    assert mapped.comments[0].chunks[0].text.startswith("Issue: PAY-123")
    assert "Increase the gateway timeout." in mapped.comments[0].chunks[0].text


def test_issue_changes_are_separate_facts_and_events():
    issue = {
        "id": "10422",
        "key": "GML-2192",
        "fields": {
            "summary": "Extend the LLM judge",
            "project": {"id": "10001", "key": "GML", "name": "GraphRAG"},
            "status": {"name": "Done", "statusCategory": {"key": "done"}},
            "assignee": {"accountId": "prins", "displayName": "Prins Kumar"},
            "updated": "2026-09-24T10:00:00.000+0000",
            "description": "Judge output now accepts gemini-3.5-flash.",
        },
        "changelog": {
            "histories": [
                {
                    "id": "7001",
                    "created": "2026-09-16T09:00:00.000+0000",
                    "author": {
                        "accountId": "prins",
                        "displayName": "Prins Kumar",
                    },
                    "items": [
                        {
                            "field": "status",
                            "fromString": "To Do",
                            "toString": "In Progress",
                        },
                        {
                            "field": "Rank",
                            "fromString": "1",
                            "toString": "2",
                        },
                    ],
                },
                {
                    "id": "7002",
                    "created": "2026-09-24T10:00:00.000+0000",
                    "author": {
                        "accountId": "automation",
                        "displayName": "Automation for Jira",
                        "accountType": "app",
                    },
                    "items": [
                        {
                            "field": "status",
                            "fromString": "In Progress",
                            "toString": "Done",
                        }
                    ],
                },
            ]
        },
    }

    mapped = JiraIssueMapper(source()).map(issue)
    changes = [
        vertex
        for vertex in mapped.vertices
        if vertex.vertex_type == "JiraChange"
    ]
    assert len(changes) == 2
    assert {vertex.attributes["field"] for vertex in changes} == {"status"}
    assert CHANGED_EDGE in {edge.edge_type for edge in mapped.edges}
    assert all(edge.target_type != "JiraChange" for edge in mapped.edges)
    assert {vertex.attributes["issue_key"] for vertex in changes} == {"GML-2192"}
    fact_text = "\n".join(fact.chunk.text for fact in mapped.facts)
    assert "Issue: GML-2192" in fact_text
    assert 'changed status from "To Do" to "In Progress"' in fact_text
    assert 'changed status from "In Progress" to "Done"' in fact_text
    assert "Rank" not in fact_text
    assert "1970" not in fact_text
    assert "Fix versions" not in fact_text
    change_facts = [
        fact for fact in mapped.facts if fact.entities
    ]
    assert len(change_facts) == 2
    assert all(
        entity[0] == "JiraChange" for fact in change_facts for entity in fact.entities
    )
    assert mapped.facts[0].chunk.chunk_id.startswith("jira:gml-2192:issue:fact:0:")
    assert all(
        fact.chunk.text.startswith("Issue: GML-2192") for fact in mapped.facts
    )


def test_issue_facts_are_upserted_directly_without_document(tmp_path, monkeypatch):
    issue = {
        "id": "10422",
        "key": "GML-2192",
        "fields": {
            "summary": "Extend the LLM judge",
            "project": {"id": "10001", "key": "GML", "name": "GraphRAG"},
            "status": {"name": "Done"},
            "description": "Judge output now accepts gemini-3.5-flash.",
        },
        "changelog": {
            "histories": [
                {
                    "id": "7001",
                    "created": "2026-09-16T09:00:00.000+0000",
                    "author": {
                        "accountId": "prins",
                        "displayName": "Prins Kumar",
                    },
                    "items": [
                        {
                            "field": "status",
                            "fromString": "To Do",
                            "toString": "In Progress",
                        }
                    ],
                }
            ]
        },
    }
    mapped = JiraIssueMapper(source()).map(issue)
    service = JiraSyncService(
        "TestGraph",
        source(),
        object(),
        store=JiraSourceStore(str(tmp_path)),
        client=object(),
    )
    captured: dict = {}
    monkeypatch.setattr(
        service,
        "_upsert_records",
        lambda vertices, edges: captured.update(vertices=vertices, edges=edges),
    )

    service._upsert_issue_facts([mapped])

    assert {vertex.vertex_type for vertex in captured["vertices"]} == {
        "DocumentChunk",
        "Content",
    }
    edge_types = {
        (edge.source_type, edge.edge_type, edge.target_type)
        for edge in captured["edges"]
    }
    assert ("DocumentChunk", "CONTAINS_ENTITY", "JiraIssue") in edge_types
    assert ("DocumentChunk", "CONTAINS_ENTITY", "JiraChange") in edge_types
    assert ("DocumentChunk", "HAS_CONTENT", "Content") in edge_types
    assert ("DocumentChunk", "IS_AFTER", "DocumentChunk") in edge_types
    assert "Document" not in {
        vertex.vertex_type for vertex in captured["vertices"]
    }


def test_long_jira_comment_drops_log_heavy_blocks_before_chunking():
    log_lines = "\n".join(
        f"2026-09-28 12:00:{index:02d} ERROR request failed"
        for index in range(80)
    )
    issue = {
        "id": "10422",
        "key": "PAY-123",
        "fields": {
            "summary": "Login timeout",
            "project": {"id": "10001", "key": "PAY", "name": "Payments"},
            "comment": {
                "comments": [
                    {
                        "id": "9001",
                        "author": {
                            "accountId": "ada",
                            "displayName": "Ada",
                        },
                        "body": (
                            "The gateway failed during checkout.\n\n"
                            f"```\n{log_lines}\n```\n\n"
                            "Please inspect the timeout configuration."
                        ),
                    }
                ]
            },
        },
    }

    mapped = JiraIssueMapper(source()).map(issue)
    content = "\n".join(
        chunk.text for chunk in mapped.comments[0].chunks
    )
    assert "The gateway failed during checkout." in content
    assert "Please inspect the timeout configuration." in content
    assert "[Log output omitted from search content.]" in content
    assert "ERROR request failed" not in content


def test_comment_chunks_are_upserted_directly_without_document(tmp_path, monkeypatch):
    issue = {
        "id": "10422",
        "key": "PAY-123",
        "fields": {
            "summary": "Login timeout",
            "project": {"id": "10001", "key": "PAY", "name": "Payments"},
            "comment": {
                "comments": [
                    {
                        "id": "9001",
                        "author": {
                            "accountId": "ada",
                            "displayName": "Ada",
                        },
                        "body": "Increase the gateway timeout.",
                    }
                ]
            },
        },
    }
    comment = JiraIssueMapper(source()).map(issue).comments[0]
    service = JiraSyncService(
        "TestGraph",
        source(),
        object(),
        store=JiraSourceStore(str(tmp_path)),
        client=object(),
    )
    captured: dict = {}
    monkeypatch.setattr(
        service,
        "_upsert_records",
        lambda vertices, edges: captured.update(
            vertices=vertices,
            edges=edges,
        ),
    )

    service._upsert_comment_chunks([comment])

    assert {vertex.vertex_type for vertex in captured["vertices"]} == {
        "DocumentChunk",
        "Content",
    }
    assert "Document" not in {
        vertex.vertex_type for vertex in captured["vertices"]
    }
    chunk_id = comment.chunks[0].chunk_id
    assert {
        (edge.source_type, edge.edge_type, edge.target_type)
        for edge in captured["edges"]
    } == {
        ("DocumentChunk", "HAS_CONTENT", "Content"),
        ("DocumentChunk", "CONTAINS_ENTITY", "JiraComment"),
        ("DocumentChunk", "CONTAINS_ENTITY", "JiraIssue"),
    }
    chunk_vertex = next(
        vertex
        for vertex in captured["vertices"]
        if vertex.vertex_type == "DocumentChunk"
    )
    assert chunk_vertex.vertex_id == chunk_id
    assert chunk_vertex.attributes["epoch_processed"] == 0


def test_comment_chunks_are_embedded_by_existing_store(tmp_path, monkeypatch):
    issue = {
        "id": "10422",
        "key": "PAY-123",
        "fields": {
            "summary": "Login timeout",
            "project": {"id": "10001", "key": "PAY", "name": "Payments"},
            "comment": {
                "comments": [
                    {
                        "id": "9001",
                        "body": "Increase the gateway timeout.",
                    }
                ]
            },
        },
    }
    comment = JiraIssueMapper(source()).map(issue).comments[0]
    embedded: list[tuple[list, list]] = []
    processed: list[tuple[str, str, dict]] = []

    class Store:
        async def aadd_embeddings(self, embeddings, metadatas):
            embedded.append((embeddings, metadatas))

    class Connection:
        def upsertVertex(self, vertex_type, vertex_id, attributes):
            processed.append((vertex_type, vertex_id, attributes))

    monkeypatch.setattr(
        "connectors.jira.sync.get_embedding_store",
        lambda **kwargs: Store(),
    )
    service = JiraSyncService(
        "TestGraph",
        source(),
        Connection(),
        store=JiraSourceStore(str(tmp_path)),
        client=object(),
    )

    service._embed_chunks(comment.chunks)

    assert embedded == [
        (
            [(comment.chunks[0].text, [])],
            [
                {
                    "vertex_id": (
                        comment.chunks[0].chunk_id,
                        "DocumentChunk",
                    )
                }
            ],
        )
    ]
    assert processed[0][:2] == (
        "DocumentChunk",
        comment.chunks[0].chunk_id,
    )
    assert processed[0][2]["epoch_processed"] > 0


def test_comment_cleanup_removes_direct_and_legacy_content(tmp_path, monkeypatch):
    direct_chunk_id = "jira:cloud-1:comment:9001:chunk:0:abc"

    class Connection:
        def getEdges(self, vertex_type, vertex_id, edge_type):
            if vertex_type == "JiraComment":
                return [
                    {
                        "to_type": "DocumentChunk",
                        "to_id": direct_chunk_id,
                    }
                ]
            if vertex_type == "Document":
                return [{"to_id": "legacy-chunk"}]
            raise AssertionError((vertex_type, vertex_id, edge_type))

        def delVerticesById(self, vertex_type, vertex_ids):
            deleted.append((vertex_type, tuple(vertex_ids)))

    deleted: list[tuple[str, tuple[str, ...]]] = []
    service = JiraSyncService(
        "TestGraph",
        source(),
        Connection(),
        store=JiraSourceStore(str(tmp_path)),
        client=object(),
    )
    monkeypatch.setattr(
        "connectors.jira.sync.get_embedding_store",
        lambda **kwargs: type(
            "Store",
            (),
            {"remove_embeddings": lambda self, ids: None},
        )(),
    )

    service._delete_comment_content(
        "jira:cloud-1:issue:10422",
        "jira:cloud-1:comment:9001",
    )

    assert ("DocumentChunk", (direct_chunk_id,)) in deleted
    assert ("Content", (direct_chunk_id,)) in deleted
    assert ("DocumentChunk", ("legacy-chunk",)) in deleted
    assert (
        "Document",
        ("jira:cloud-1:issue:10422:comment-doc:9001",),
    ) in deleted


def test_legacy_comment_migration_resets_checkpoint_only_once(tmp_path):
    store = JiraSourceStore(str(tmp_path))
    configured = store.upsert("TestGraph", source())
    configured.sync.checkpoint = datetime(2026, 9, 24, tzinfo=timezone.utc)
    store.update_runtime_state("TestGraph", configured)

    class Connection:
        def getVertices(self, vertex_type, select=""):
            assert vertex_type == "Document"
            assert select == "id"
            return [
                {
                    "v_id": (
                        "jira:cloud-1:issue:10422:"
                        "comment-doc:9001"
                    )
                }
            ]

    service = JiraSyncService(
        "TestGraph",
        store.get("TestGraph", "jira-acme"),
        Connection(),
        store=store,
        client=object(),
    )
    service._prepare_legacy_comment_migration()

    migrated = store.get("TestGraph", "jira-acme")
    assert migrated.sync.checkpoint is None
    assert migrated.sync.migrating_legacy_comments is True

    migrated.sync.checkpoint = datetime(2026, 9, 25, tzinfo=timezone.utc)
    store.update_runtime_state("TestGraph", migrated)
    resumed = JiraSyncService(
        "TestGraph",
        store.get("TestGraph", "jira-acme"),
        Connection(),
        store=store,
        client=object(),
    )
    resumed._prepare_legacy_comment_migration()
    assert store.get(
        "TestGraph",
        "jira-acme",
    ).sync.checkpoint == datetime(2026, 9, 25, tzinfo=timezone.utc)


def test_schema_is_bounded():
    proposal = jira_schema_proposal()
    assert {vertex.name for vertex in proposal.vertices} == {
        "Attachment",
        "JiraChange",
        "JiraComment",
        "JiraIssue",
        "Person",
    }
    assert {edge.name for edge in proposal.edges} == {
        ASSIGNED_TO_EDGE,
        REPORTED_EDGE,
        AUTHORED_EDGE,
        CHANGED_EDGE,
        PART_OF_EDGE,
        RELATES_TO_EDGE,
    }


def test_store_only_preserves_manually_configured_token(tmp_path):
    store = JiraSourceStore(str(tmp_path))
    original = source()
    tested_at = datetime(2026, 9, 24, tzinfo=timezone.utc)
    store.upsert("TestGraph", original)
    config_path = tmp_path / "TestGraph" / "data_sources.json"
    payload = json.loads(config_path.read_text())
    assert "api_token" not in payload["sources"][0]["connection"]

    payload["sources"][0]["connection"]["api_token"] = "configured-secret"
    config_path.write_text(json.dumps(payload))
    runtime_source = store.get("TestGraph", "jira-acme")
    runtime_source.sync.last_tested_at = tested_at
    store.update_runtime_state("TestGraph", runtime_source)
    redacted = store.list("TestGraph")[0]
    assert redacted["connection"]["api_token"] == ""

    submitted = JiraDataSource.model_validate(redacted)
    submitted.display_name = "Renamed"
    store.upsert("TestGraph", submitted)
    assert (
        store.get("TestGraph", "jira-acme").connection.api_token
        == "configured-secret"
    )
    assert store.get("TestGraph", "jira-acme").sync.last_tested_at == tested_at

    changed_credentials = store.get("TestGraph", "jira-acme")
    changed_credentials.connection.api_token = "new-secret"
    store.upsert("TestGraph", changed_credentials)
    assert (
        store.get("TestGraph", "jira-acme").connection.api_token
        == "configured-secret"
    )

    submitted.display_name = "Renamed again"
    store.upsert("TestGraph", submitted)

def test_store_resets_checkpoint_when_ingestion_filters_change(tmp_path):
    store = JiraSourceStore(str(tmp_path))
    store.upsert("TestGraph", source())
    configured = store.get("TestGraph", "jira-acme")
    configured.sync.checkpoint = datetime(2026, 9, 24, tzinfo=timezone.utc)
    configured.sync.last_error = "simulated shutdown"
    configured.sync.failed_issue_keys = ["PAY-123"]
    store.update_runtime_state("TestGraph", configured)

    changed = store.get("TestGraph", "jira-acme")
    changed.scope.created_after = date(2026, 1, 1)
    store.upsert("TestGraph", changed)

    stored = store.get("TestGraph", "jira-acme")
    assert stored.sync.checkpoint is None
    assert stored.sync.failed_issue_keys == []
    assert stored.sync.last_error is None


class SchemaConnection:
    def __init__(self):
        proposal = jira_schema_proposal()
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
        self.edges = {
            edge.name: {
                "FromVertexTypeName": edge.pairs[0][0],
                "ToVertexTypeName": edge.pairs[0][1],
                "IsDirected": edge.directed,
                "Attributes": [
                    {
                        "AttributeName": attribute.name,
                        "AttributeType": {"Name": attribute.type},
                    }
                    for attribute in edge.attributes
                ],
            }
            for edge in proposal.edges
        }
        self.edges["CONTAINS_ENTITY"] = {
            "FromVertexTypeName": "*",
            "ToVertexTypeName": "*",
            "IsDirected": True,
            "EdgePairs": [
                {"From": source_type, "To": vertex.name}
                for vertex in proposal.vertices
                for source_type in ("Document", "DocumentChunk")
            ],
        }
        self.edges["HAS_CHILD"] = {
            "FromVertexTypeName": "Document",
            "ToVertexTypeName": "DocumentChunk",
            "IsDirected": True,
        }
        self.edges["HAS_CONTENT"] = {
            "FromVertexTypeName": "*",
            "ToVertexTypeName": "*",
            "IsDirected": True,
            "EdgePairs": [
                {"From": "Document", "To": "Content"},
                {"From": "DocumentChunk", "To": "Content"},
            ],
        }

    def getVertexTypes(self):
        return list(self.vertices)

    def getVertexType(self, name):
        return self.vertices[name]

    def getEdgeTypes(self):
        return list(self.edges)

    def getEdgeType(self, name):
        return self.edges[name]


def test_schema_status_detects_installed_and_conflicting_schema():
    conn = SchemaConnection()
    assert jira_schema_status(conn)["status"] == "installed"

    issue_attributes = conn.vertices["JiraIssue"]["Attributes"]
    next(
        attribute
        for attribute in issue_attributes
        if attribute["AttributeName"] == "story_points"
    )["AttributeType"]["Name"] = "STRING"
    result = jira_schema_status(conn)
    assert result["status"] == "conflict"
    assert "JiraIssue.story_points must be DOUBLE" in result["conflicts"][0]


def test_schema_status_marks_partial_graph_incomplete():
    conn = SchemaConnection()
    conn.vertices.pop("JiraComment")
    conn.edges.pop(AUTHORED_EDGE)
    conn.edges["CONTAINS_ENTITY"]["EdgePairs"] = [
        pair
        for pair in conn.edges["CONTAINS_ENTITY"]["EdgePairs"]
        if pair["To"] != "JiraComment"
    ]

    result = jira_schema_status(conn)
    assert result["status"] == "incomplete"


def _incremental_jql(account_time_zone):
    """The JQL of an incremental search from a checkpoint of 08:59:53 PST,
    for an account in the given time zone."""
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/rest/api/3/myself":
            return httpx.Response(200, json={"timeZone": account_time_zone})
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"issues": []})

    configured = source(scope={"project_keys": ["PAY"]})
    configured.sync.checkpoint = datetime.fromisoformat(
        "2026-12-14T08:59:53-08:00"
    )
    configured.sync.overlap_seconds = 120
    http_client = httpx.Client(
        base_url="https://acme.atlassian.net",
        transport=httpx.MockTransport(handler),
    )
    list(JiraCloudClient(configured, client=http_client).iter_issues())
    return bodies[0]["jql"]


def test_incremental_search_writes_the_checkpoint_in_the_account_time_zone():
    # Jira reads a JQL date in the account's time zone. In UTC this
    # checkpoint is 16:57, which a Los Angeles account would read as eight
    # hours later, so the search missed every issue updated since.
    assert 'updated >= "2026-12-14 08:57"' in _incremental_jql("America/Los_Angeles")
    assert 'updated >= "2026-12-14 22:27"' in _incremental_jql("Asia/Kolkata")
    assert 'updated >= "2026-12-14 16:57"' in _incremental_jql("UTC")


def test_incremental_search_uses_utc_when_the_time_zone_is_unknown():
    assert 'updated >= "2026-12-14 16:57"' in _incremental_jql("Not/AZone")
