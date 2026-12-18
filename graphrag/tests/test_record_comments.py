"""record_comments: the bundled query a connector schema installs, and the
agent tool that reads a record's comments with their text."""

from types import SimpleNamespace

from connectors.framework import schema as framework_schema
from connectors.framework.definition import load_builtin
from tools import graphrag_tools as gt
from tools import tool_registry


class FakeConn:
    def __init__(self, edge_types=("HAS_COMMENT",), result=None, error=None):
        self.edge_types = list(edge_types)
        self.result = result
        self.error = error
        self.calls = []
        self.edge_type_reads = 0

    def getEdgeTypes(self):
        self.edge_type_reads += 1
        return self.edge_types

    def runInstalledQuery(self, name, params):
        self.calls.append((name, params))
        if self.error:
            raise self.error
        return self.result


def _ctx(conn):
    return SimpleNamespace(conn=conn, graphrag_cfg={}, external_tools={}, emit=lambda message: None)


def test_a_connector_with_comments_gets_the_query_and_its_file_exists():
    definition = load_builtin("zendesk")
    assert framework_schema.queries(definition) == [framework_schema.RECORD_COMMENTS]
    text = (framework_schema._QUERY_DIR / "record_comments.gsql").read_text()
    assert "CREATE OR REPLACE DISTRIBUTED QUERY record_comments(VERTEX record" in text
    assert "HAS_COMMENT" in text and "HAS_CHUNK" in text and "HAS_CONTENT" in text


def test_installed_query_names_come_from_the_endpoints():
    conn = SimpleNamespace(getInstalledQueries=lambda: {"GET /query/G/record_comments": {}, "GET /query/G/other": {}})
    assert framework_schema.installed_queries(conn) == {"record_comments", "other"}

    def broken():
        raise RuntimeError("down")

    assert framework_schema.installed_queries(SimpleNamespace(getInstalledQueries=broken)) is None


def test_comments_come_back_oldest_first_with_their_chunks_in_order():
    result = [
        {
            "comments": [
                {
                    "v_id": "zendesk:acme:comment:2",
                    "v_type": "ZendeskComment",
                    "attributes": {
                        "created": "2026-02-02T00:00:00Z",
                        "visibility": "public",
                        "@text": "",
                        "@parts": [{"idx": 1, "text": "second part"}, {"idx": 0, "text": "first part"}],
                    },
                },
                {
                    "v_id": "zendesk:acme:comment:1",
                    "v_type": "ZendeskComment",
                    "attributes": {"created": "2026-01-01T00:00:00Z", "visibility": "internal", "@parts": []},
                },
            ]
        }
    ]
    conn = FakeConn(result=result)
    out = gt.record_comments(_ctx(conn), "ZendeskTicket", "zendesk:acme:ticket:7", max_comments=5000)

    assert out["ok"]
    assert conn.calls == [
        ("record_comments", {"record": ("zendesk:acme:ticket:7", "ZendeskTicket"), "max_comments": 1000})
    ]
    comments = out["context"]["comments"]
    assert [comment["id"] for comment in comments] == ["zendesk:acme:comment:1", "zendesk:acme:comment:2"]
    assert comments[1]["text"] == "first part\nsecond part"
    assert comments[0]["text"] == ""
    assert not any(key.startswith("@") for comment in comments for key in comment)


def test_no_comments_and_query_errors_are_not_ok():
    assert not gt.record_comments(_ctx(FakeConn(result=[{"comments": []}])), "ZendeskTicket", "t")["ok"]
    failed = gt.record_comments(_ctx(FakeConn(error=RuntimeError("not installed"))), "ZendeskTicket", "t")
    assert not failed["ok"] and "not installed" in failed["summary"]
    assert not gt.record_comments(_ctx(FakeConn()), "", "t")["ok"]


def test_the_tool_is_offered_only_on_graphs_with_comment_edges():
    with_comments = _ctx(FakeConn(edge_types=["HAS_COMMENT", "HAS_CHUNK"]))
    without = _ctx(FakeConn(edge_types=["HAS_CONTENT"]))
    assert tool_registry.RECORD_COMMENTS_TOOL in tool_registry.tool_names(with_comments)
    assert tool_registry.RECORD_COMMENTS_TOOL not in tool_registry.tool_names(without)
    assert tool_registry.RECORD_COMMENTS_TOOL not in tool_registry.tool_names(None)
    tool_registry.tool_names(with_comments)
    assert with_comments.conn.edge_type_reads == 1
