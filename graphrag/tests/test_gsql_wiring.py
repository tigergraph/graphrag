"""use_cypher picks the query step: openCypher when it is set, GSQL when it
is not, in the classic engine, the agentic engine and the Deep Agent."""
import types
import unittest
from unittest import mock

try:
    from tools import graphrag_tools as gt
    from agent.agent_graph import TigerGraphAgentGraph
except ImportError as exc:  # needs the app environment
    raise unittest.SkipTest(f"app environment unavailable: {exc}")

_FUNC = "getVertexCount('Document')"
_BODY = "S = SELECT d FROM Document:d LIMIT 3;\nPRINT S;"
_ROWS = [{"S": [{"v_id": "d1"}]}]


def _ctx(use_cypher, runs=None):
    mapping = types.SimpleNamespace(
        target_vertex_types=["Document"], target_vertex_attributes={}, target_vertex_ids={},
        target_edge_types=[], target_edge_attributes={},
    )
    conn = mock.Mock(graphname="G")
    conn.checkQuerySemantic.return_value = {"warnings": [], "errors": []}
    conn.runInterpretedQuery.side_effect = runs or [_ROWS]
    return types.SimpleNamespace(
        emit=lambda *a, **k: None, conversation=[], use_cypher=use_cypher,
        mq2s=mock.Mock(_run=mock.Mock(return_value=mapping)),
        gen_func=mock.Mock(_run=mock.Mock(return_value={"function_call": _FUNC, "result": "[]"})),
        cypher_gen=mock.Mock(_run=mock.Mock(return_value="MATCH (d:Document) RETURN d")) if use_cypher else None,
        gsql_gen=None if use_cypher else mock.Mock(_run=mock.Mock(return_value=_BODY)),
        conn=conn, graphrag_cfg={},
    )


class TestStructuralRetrieve(unittest.TestCase):
    def test_gsql_runs_after_the_function_call_finds_nothing(self):
        ctx = _ctx(use_cypher=False)
        out = gt.structural_retrieve(ctx, "q")
        self.assertTrue(out["ok"])
        self.assertEqual(out["query"], _BODY)
        self.assertEqual(out["attempts"], [{"query": _FUNC, "outcome": "no rows"}])
        self.assertIn("CREATE QUERY answer_question() FOR GRAPH G", out["context"]["reasoning"])
        sent = ctx.conn.runInterpretedQuery.call_args[0][0]
        self.assertTrue(sent.startswith("INTERPRET QUERY () FOR GRAPH G {"))

    def test_cypher_is_unchanged_when_use_cypher(self):
        ctx = _ctx(use_cypher=True)
        out = gt.structural_retrieve(ctx, "q")
        self.assertTrue(out["ok"])
        self.assertEqual(out["query"], "MATCH (d:Document) RETURN d")
        sent = ctx.conn.runInterpretedQuery.call_args[0][0]
        self.assertTrue(sent.startswith("INTERPRET OPENCYPHER QUERY"))

    def test_refused_gsql_never_runs(self):
        ctx = _ctx(use_cypher=False)
        ctx.gsql_gen._run.side_effect = ["DELETE d FROM Document:d;"] * 3
        out = gt.structural_retrieve(ctx, "q")
        self.assertFalse(out["ok"])
        ctx.conn.runInterpretedQuery.assert_not_called()
        ctx.conn.checkQuerySemantic.assert_not_called()


class TestClassicEngine(unittest.TestCase):
    def _graph(self, cypher, gsql):
        with mock.patch("agent.agent_graph.get_graphrag_config", return_value={}):
            g = TigerGraphAgentGraph(mock.Mock(), mock.Mock(graphname="G"), mock.Mock(), mock.Mock(),
                                     mock.Mock(), mock.Mock(), cypher_gen_tool=cypher,
                                     gsql_gen_tool=gsql)
        return set(g.create_graph().get_graph().nodes)

    def test_gsql_node_when_not_use_cypher(self):
        nodes = self._graph(None, mock.Mock())
        self.assertIn("generate_gsql", nodes)
        self.assertNotIn("generate_cypher", nodes)

    def test_cypher_node_when_use_cypher(self):
        nodes = self._graph(mock.Mock(), mock.Mock())
        self.assertIn("generate_cypher", nodes)
        self.assertNotIn("generate_gsql", nodes)

    def test_gsql_node_answers_with_the_saveable_query(self):
        node = object.__new__(TigerGraphAgentGraph)
        node.emit_progress = lambda *a, **k: None
        node.gsql_gen = mock.Mock(_run=mock.Mock(return_value=_BODY))
        node.db_connection = mock.Mock(graphname="G")
        node.db_connection.checkQuerySemantic.return_value = {"warnings": [], "errors": []}
        node.db_connection.runInterpretedQuery.return_value = _ROWS
        state = node.generate_gsql({"question": "Which documents?"})
        self.assertEqual(state["lookup_source"], "gsql")
        self.assertEqual(state["context"]["gsql"], _BODY)
        self.assertEqual(state["context"]["result"], _ROWS[0])
        self.assertIn("CREATE QUERY answer_question() FOR GRAPH G", state["context"]["reasoning"])

    def test_gsql_node_records_the_error(self):
        node = object.__new__(TigerGraphAgentGraph)
        node.emit_progress = lambda *a, **k: None
        node.gsql_gen = mock.Mock(_run=mock.Mock(return_value="DELETE d FROM Document:d;"))
        node.db_connection = mock.Mock(graphname="G")
        state = node.generate_gsql({"question": "Delete documents"})
        self.assertTrue(state["context"]["error"])
        self.assertEqual(state["error_history"][-1]["error_step"], "generate_gsql")
        node.db_connection.runInterpretedQuery.assert_not_called()


class TestAgentBuilds(unittest.TestCase):
    def _agent(self, use_cypher):
        from agent import agent as classic
        with mock.patch.object(classic, "TigerGraphAgentGraph") as graph, \
                mock.patch.object(classic, "GenerateFunction"), \
                mock.patch.object(classic, "MapQuestionToSchema"):
            store = mock.Mock()
            store.conn.graphname = "G"
            classic.TigerGraphAgent(mock.Mock(), mock.Mock(graphname="G"), mock.Mock(model_name="m"),
                                    store, use_cypher=use_cypher)
        return graph.call_args.kwargs

    def test_classic_agent_passes_the_gsql_generator(self):
        kwargs = self._agent(use_cypher=False)
        self.assertIsNone(kwargs["cypher_gen_tool"])
        self.assertEqual(type(kwargs["gsql_gen_tool"]).__name__, "GenerateGSQL")

    def test_classic_agent_passes_the_cypher_generator(self):
        kwargs = self._agent(use_cypher=True)
        self.assertEqual(type(kwargs["cypher_gen_tool"]).__name__, "GenerateCypher")
        self.assertIsNone(kwargs["gsql_gen_tool"])

    def test_agentic_agent(self):
        from agent.agentic_agent import AgenticAgent
        store = mock.Mock()
        store.conn.graphname = "G"
        with mock.patch("agent.agentic_agent.GenerateFunction"), \
                mock.patch("agent.agentic_agent.MapQuestionToSchema"):
            off = AgenticAgent(mock.Mock(), mock.Mock(graphname="G"), mock.Mock(model_name="m"), store,
                               use_cypher=False)
            on = AgenticAgent(mock.Mock(), mock.Mock(graphname="G"), mock.Mock(model_name="m"), store,
                              use_cypher=True)
        self.assertIsNone(off.cypher_gen)
        self.assertEqual(type(off.gsql_gen).__name__, "GenerateGSQL")
        self.assertEqual(type(on.cypher_gen).__name__, "GenerateCypher")
        self.assertIsNone(on.gsql_gen)


class TestDeepAgent(unittest.TestCase):
    def _tools(self, use_cypher, conn):
        from deep_agent.tools import ToolEnv, build_tools
        env = ToolEnv(graph_ctx=types.SimpleNamespace(conn=conn, graphrag_cfg={}), use_cypher=use_cypher)
        return {t.name: t for t in build_tools(env)["tigergraph"]}

    def test_gsql_tool_replaces_the_cypher_tool(self):
        off = self._tools(False, mock.Mock(graphname="G"))
        on = self._tools(True, mock.Mock(graphname="G"))
        self.assertIn("run_gsql_query", off)
        self.assertNotIn("run_cypher_query", off)
        self.assertIn("run_cypher_query", on)
        self.assertNotIn("run_gsql_query", on)

    def test_gsql_tool_carries_the_tips(self):
        args = self._tools(False, mock.Mock(graphname="G"))["run_gsql_query"].args_schema
        text = args.model_json_schema()["properties"]["gsql"]["description"]
        self.assertIn("lower(", text)
        self.assertIn("every filter the question names", text)
        self.assertIn("one path", text)

    def test_prompts_name_the_tool_that_is_offered(self):
        from deep_agent import prompts
        self.assertIn("run_gsql_query", prompts.main_prompt("G", "2026-01-01", False))
        self.assertNotIn("run_cypher_query", prompts.main_prompt("G", "2026-01-01", False))
        self.assertIn("run_cypher_query", prompts.main_prompt("G", "2026-01-01", True))
        self.assertIn("run_gsql_query", prompts.graph_analyst_prompt("G", False))

    def test_gsql_tool_runs_a_read_and_refuses_a_write(self):
        import json
        conn = mock.Mock(graphname="G")
        conn.checkQuerySemantic.return_value = {"warnings": [], "errors": []}
        conn.runInterpretedQuery.return_value = _ROWS
        tool = self._tools(False, conn)["run_gsql_query"]
        ok = json.loads(tool.invoke({"gsql": f"```gsql\n{_BODY}\n```"}))
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["query"], _BODY)
        self.assertIn("CREATE QUERY answer_question()", ok["saveable_query"])
        refused = json.loads(tool.invoke({"gsql": "DELETE d FROM Document:d;"}))
        self.assertFalse(refused["ok"])
        self.assertIn("Refused", refused["errors"][0])
        self.assertEqual(conn.runInterpretedQuery.call_count, 1)


if __name__ == "__main__":
    unittest.main()


class TestUseCypherSetting(unittest.TestCase):
    """graphrag_config.use_cypher picks the language; USE_CYPHER applies only
    when it is not set, and openCypher is the default."""

    def _resolve(self, cfg, env=None):
        from common import config
        environ = {} if env is None else {"USE_CYPHER": env}
        with mock.patch.object(config, "get_graphrag_config", return_value=cfg), \
                mock.patch.dict("os.environ", environ, clear=False):
            if env is None:
                import os
                os.environ.pop("USE_CYPHER", None)
            return config.get_use_cypher("G")

    def test_default_is_opencypher(self):
        self.assertTrue(self._resolve({}))

    def test_env_applies_when_config_is_not_set(self):
        self.assertFalse(self._resolve({}, env="false"))
        self.assertTrue(self._resolve({}, env="true"))

    def test_config_overrides_env(self):
        self.assertFalse(self._resolve({"use_cypher": False}, env="true"))
        self.assertTrue(self._resolve({"use_cypher": True}, env="false"))
        self.assertFalse(self._resolve({"use_cypher": "false"}))
