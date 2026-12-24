"""The sync run record the connector router keeps for the UI."""


def test_a_run_record_stores_its_own_id():
    from routers import connectors

    connectors._set_run("r1", run_id="r1", status="queued")
    connectors._set_run("r1", status="running")
    assert connectors._runs["r1"] == {"run_id": "r1", "status": "running"}


def test_the_check_route_reads_without_an_installed_schema(monkeypatch):
    import httpx
    from connectors.framework.definition import parse
    from connectors.framework.rest_adapter import RestAdapter
    from connectors.framework.source import DataSource
    from routers import connectors
    from test_connector_authoring import PAGE, wiki

    source = DataSource.model_validate({"id": "w", "type": "team_wiki", "display_name": "W", "connection": {"api_token": "k"}})
    reply = httpx.MockTransport(lambda request: httpx.Response(200, json={"results": [PAGE]}))
    monkeypatch.setattr(connectors, "_require_access", lambda *args: None)
    monkeypatch.setattr(connectors, "_connection", lambda *args: (_ for _ in ()).throw(AssertionError("the graph was used")))
    monkeypatch.setattr(connectors, "_definition", lambda *args: parse(wiki()))
    monkeypatch.setattr(connectors, "_source", lambda *args: source)
    monkeypatch.setattr(connectors, "adapter_for", lambda definition, found: RestAdapter(definition, found, transport=reply))
    result = connectors.check_source("g", "team_wiki", "w", None)
    assert result["ok"] and result["records_read"] == 1
