"""Installed queries as agent tools: the description format (stage 1), the
stored tool list and admin registration (stage 2)."""

import json
import os
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from fastapi import HTTPException

from tools import gsql_query_tools as qt

BLOCK = (
    "Owned by the data team.\n"
    "[GRAPHRAG_TOOL]\n"
    "Returns: the number of orders placed in each month\n"
    "Use for: questions about order volume over time\n"
    "Do not use for: revenue amounts\n"
    "Output: month (YYYY-MM), orders (count)\n"
    "[/GRAPHRAG_TOOL]"
)


class FakeConn:
    """getQueryDescription / getQueryMetadata / runInstalledQuery as TigerGraph
    returns them."""

    def __init__(self, queries=None, installed=None, created=None, installing=None, writes=None):
        self.queries = queries or {}
        self.installed = installed if installed is not None else set(self.queries)
        self.created = created if created is not None else set(self.queries) | self.installed
        self.installing = installing or set()
        self.writes = writes or set()
        self.calls = []
        self.graphname = "G"

    def getQueryInfo(self, queryName=None):
        self.calls.append(("getQueryInfo",) if queryName is None else ("getQueryInfo", queryName))
        return [{"name": n, "installed": n in self.installed, "installing": n in self.installing,
                 "graphUpdate": n in self.writes}
                for n in sorted(self.created) if queryName in (None, n)]

    def getQueryContent(self, name):
        self.calls.append(("getQueryContent", name))
        if name not in self.created:
            raise Exception(f"Query {name} does not exist.")
        return {"queryContent": f"CREATE OR REPLACE QUERY {name}(INT top = 5) FOR GRAPH G {{\n  PRINT 1;\n}}"}

    def runInterpretedQuery(self, text, params=None):
        self.calls.append(("runInterpretedQuery", text, params))
        return self.run_result if self.run_result is not None else [{"rows": 2}]

    def getInstalledQueries(self, fmt="list"):
        self.calls.append("getInstalledQueries")
        return sorted(self.installed)

    def getQueryDescription(self, names):
        self.calls.append(("getQueryDescription", tuple(names)))
        out = []
        for n in names:
            q = self.queries.get(n, {})
            row = {"queryName": n, "parameters": q.get("described", [])}
            if q.get("description") is not None:
                row["description"] = q["description"]
            out.append(row)
        return out

    def getQueryMetadata(self, name):
        self.calls.append(("getQueryMetadata", name))
        return {"input": self.queries.get(name, {}).get("typed", [])}

    run_error = None
    run_result = None

    def runInstalledQuery(self, name, params=None):
        self.calls.append(("runInstalledQuery", name, params))
        if name not in self.installed:
            raise Exception(f"The query '{name}' does not exist on graph G.")
        if self.run_error:
            raise Exception(self.run_error)
        return self.run_result if self.run_result is not None else [{"rows": 3}]


ORDERS = {
    "description": BLOCK,
    "described": [
        {"paramName": "since", "description": "First day, YYYY-MM-DD, such as 2024-01-31"},
        {"paramName": "top_k", "defaultValue": "5l", "description": "How many months"},
        {"paramName": "vec", "description": "An embedding"},
        {"paramName": "v", "description": "Any vertex"},
        {"paramName": "doc", "description": "A document id"},
        {"paramName": "ratio", "defaultValue": "1.5"},
        {"paramName": "verbose", "defaultValue": "false"},
    ],
    "typed": [
        {"since": "datetime"}, {"top_k": "uint"}, {"vec": "LIST<float>"},
        {"v": "vertex"}, {"doc": "vertex<Document>"}, {"ratio": "float"}, {"verbose": "bool"},
    ],
}


class TestDescriptionFormat(unittest.TestCase):
    def test_block_is_parsed_and_other_text_kept(self):
        fields, other, problem = qt.parse_tool_block(BLOCK)
        self.assertIsNone(problem)
        self.assertEqual(other, "Owned by the data team.")
        self.assertEqual(fields["returns"], "the number of orders placed in each month")
        self.assertEqual(fields["output"], "month (YYYY-MM), orders (count)")

    def test_value_may_continue_on_the_next_line(self):
        fields, _, _ = qt.parse_tool_block(
            "[GRAPHRAG_TOOL]\nReturns: the orders\nof each month\nUse for: volume\n[/GRAPHRAG_TOOL]")
        self.assertEqual(fields["returns"], "the orders of each month")

    def test_skip_reasons(self):
        cases = {
            "": "no tool block",
            "plain text only": "no tool block",
            "[GRAPHRAG_TOOL]": "no closing",
            "[GRAPHRAG_TOOL][/GRAPHRAG_TOOL]": '"Returns:"',
            "[GRAPHRAG_TOOL]\nReturns: x\n[/GRAPHRAG_TOOL]": '"Use for:"',
            "[GRAPHRAG_TOOL]\nhello\nReturns: x\nUse for: y\n[/GRAPHRAG_TOOL]": "unexpected text",
        }
        for text, reason in cases.items():
            fields, _, problem = qt.parse_tool_block(text)
            self.assertIsNone(fields, text)
            self.assertIn(reason, problem, text)

    def test_marker_alone_is_not_a_tool(self):
        state = qt.evaluate_query("q", {"description": "[GRAPHRAG_TOOL]", "parameters": []}, [])
        self.assertFalse(state["ok"])

    def test_write_keeps_other_text_and_remove_drops_only_the_block(self):
        fields, _, _ = qt.parse_tool_block(BLOCK)
        new = qt.with_tool_block("Owned by the data team.\n[GRAPHRAG_TOOL]\nReturns: old\n[/GRAPHRAG_TOOL]",
                                 {**fields, "returns": "new"})
        self.assertTrue(new.startswith("Owned by the data team.\n[GRAPHRAG_TOOL]\nReturns: new"))
        self.assertEqual(qt.without_tool_block(BLOCK), "Owned by the data team.")
        self.assertEqual(qt.without_tool_block("[GRAPHRAG_TOOL]\nReturns: x\nUse for: y\n[/GRAPHRAG_TOOL]"), "")

    def test_parameter_without_default_needs_a_description(self):
        state = qt.evaluate_query("q", {
            "description": BLOCK,
            "parameters": [{"paramName": "since"}, {"paramName": "k", "defaultValue": "3l"}],
        }, [{"since": "datetime"}, {"k": "int"}])
        self.assertFalse(state["ok"])
        self.assertEqual(state["reason"], "no description for parameter since")


class TestSchema(unittest.TestCase):
    def setUp(self):
        self.params = qt.build_params(ORDERS["described"], ORDERS["typed"])
        self.schema = qt.args_schema(self.params)
        self.props = self.schema["properties"]

    def test_descriptions_and_defaults_come_from_tigergraph(self):
        self.assertIn("YYYY-MM-DD", self.props["since"]["description"])
        self.assertEqual(self.props["top_k"]["default"], 5)
        self.assertEqual(self.props["ratio"]["default"], 1.5)
        self.assertIs(self.props["verbose"]["default"], False)

    def test_only_parameters_without_a_default_are_required(self):
        self.assertEqual(sorted(self.schema["required"]), ["doc", "since", "v", "vec"])

    def test_types(self):
        self.assertEqual(self.props["vec"]["items"], {"type": "number"})
        self.assertEqual(self.props["top_k"]["minimum"], 0)
        self.assertEqual(self.props["v"]["type"], "object")
        self.assertEqual(self.props["v"]["required"], ["id", "type"])
        self.assertEqual(self.props["doc"]["type"], "string")
        self.assertIn("Document", self.props["doc"]["description"])

    def test_untyped_vertex_is_passed_with_its_type(self):
        args = qt._to_query_args(self.params, {"v": {"id": "p1", "type": "Person"},
                                               "doc": "d1", "top_k": None})
        self.assertEqual(args, {"v": ("p1", "Person"), "doc": "d1"})


class _StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        qt._cache.clear()

    def tearDown(self):
        os.chdir(self.cwd)
        self.tmp.cleanup()


class TestStoredList(_StoreTest):
    def test_register_saves_the_tool_and_agents_load_it_without_tigergraph(self):
        conn = FakeConn({"orders": ORDERS})
        result = qt.register(conn, "G", ["orders"], "alice")
        self.assertEqual(result, {"registered": ["orders"], "failed": []})
        with open(os.path.join("configs", "graph_configs", "G", "query_tools.json")) as f:
            saved = json.load(f)["tools"][0]
        self.assertEqual(saved["query"], "orders")
        self.assertEqual(saved["registered_by"], "alice")
        self.assertIn("registered_at", saved)
        self.assertEqual([p["name"] for p in saved["params"]][:2], ["since", "top_k"])

        tools = qt.registered_query_tools("G")
        self.assertEqual(list(tools), ["graphrag__gsql__orders"])
        self.assertIn("Returns the number of orders", tools["graphrag__gsql__orders"].description)
        self.assertEqual(tools["graphrag__gsql__orders"].args_schema_json["properties"]["top_k"]["default"], 5)

    def test_register_refuses_a_query_without_a_valid_block(self):
        conn = FakeConn({"plain": {"description": "[GRAPHRAG_TOOL]", "described": [], "typed": []}})
        result = qt.register(conn, "G", ["plain", "gone"], "alice")
        self.assertEqual(result["registered"], [])
        reasons = {f["name"]: f["reason"] for f in result["failed"]}
        self.assertIn("no closing", reasons["plain"])
        self.assertEqual(reasons["gone"], "the query does not exist")
        self.assertEqual(qt.load_registered("G"), {})

    def test_unregister_removes_only_the_stored_tool(self):
        qt.register(FakeConn({"orders": ORDERS}), "G", ["orders"], "alice")
        self.assertEqual(qt.unregister("G", ["orders", "other"]), ["orders"])
        self.assertEqual(qt.registered_query_tools("G"), {})

    def test_discover_reads_descriptions_once_and_marks_changes(self):
        queries = {"orders": dict(ORDERS), "internal": {"description": None}}
        conn = FakeConn(queries)
        qt.register(conn, "G", ["orders"], "alice")
        conn.calls.clear()
        result = qt.discover(conn, "G", qt.load_registered("G"))
        desc_calls = [c for c in conn.calls if c[0] == "getQueryDescription"]
        self.assertEqual(len(desc_calls), 1)
        self.assertEqual(result["matching"][0]["status"], "registered")
        self.assertEqual(result["skipped"], [{"name": "internal", "ok": False, "reason": "no tool block"}])

        queries["orders"] = {**ORDERS, "description": BLOCK.replace("each month", "each week")}
        result = qt.discover(conn, "G", qt.load_registered("G"))
        self.assertEqual(result["matching"][0]["status"], "changed")

        conn.installed = set()
        result = qt.discover(conn, "G", qt.load_registered("G"))
        self.assertEqual(result["matching"][0]["installed"], False)
        self.assertEqual(result["missing"], [])

        conn.created = {"internal"}
        result = qt.discover(conn, "G", qt.load_registered("G"))
        self.assertEqual(result["missing"], [{"name": "orders", "reason": "the query does not exist"}])

    def test_descriptions_are_read_in_batches(self):
        names = [f"q{i}" for i in range(qt.DESCRIPTION_BATCH * 2 + 3)]
        conn = FakeConn({n: {"description": "x"} for n in names})
        rows = qt.read_descriptions(conn, "G", names)
        self.assertEqual(len(rows), len(names))
        sizes = [len(c[1]) for c in conn.calls if c[0] == "getQueryDescription"]
        self.assertEqual(sizes, [qt.DESCRIPTION_BATCH, qt.DESCRIPTION_BATCH, 3])

    def test_running_a_dropped_query_returns_a_clear_error(self):
        conn = FakeConn({"orders": ORDERS})
        qt.register(conn, "G", ["orders"], "alice")
        conn.installed, conn.created = set(), set()
        tool = qt.registered_query_tools("G")["graphrag__gsql__orders"]
        ctx = SimpleNamespace(conn=conn, emit=lambda msg: None)
        out = tool.fn(ctx, since="2024-01-01", vec=[0.1], v={"id": "1", "type": "P"}, doc="d")
        self.assertFalse(out["ok"])
        self.assertIn("no longer exists", out["summary"])

    def test_a_query_that_is_not_installed_runs_interpreted(self):
        conn = FakeConn({"orders": ORDERS}, installed=set())
        qt.register(conn, "G", ["orders"], "alice")
        conn.calls.clear()
        out = self._run(conn)
        self.assertTrue(out["ok"])
        self.assertNotIn("runInstalledQuery", [c[0] for c in conn.calls])
        run = [c for c in conn.calls if c[0] == "runInterpretedQuery"]
        self.assertEqual(len(run), 1)
        self.assertTrue(run[0][1].startswith("INTERPRET QUERY (INT top = 5) FOR GRAPH G"))
        self.assertEqual(run[0][2]["since"], "2024-01-01")

        # Once installed, the next run runs installed.
        conn.installed = {"orders"}
        conn.calls.clear()
        self.assertTrue(self._run(conn)["ok"])
        self.assertEqual(conn.calls[-1][0], "runInstalledQuery")

    def test_an_installed_query_does_not_run_interpreted(self):
        conn = FakeConn({"orders": ORDERS})
        qt.register(conn, "G", ["orders"], "alice")
        conn.calls.clear()
        self.assertTrue(self._run(conn)["ok"])
        self.assertEqual([c[0] for c in conn.calls], ["getQueryInfo", "runInstalledQuery"])
        self.assertEqual(conn.calls[0], ("getQueryInfo", "orders"))

    def test_a_query_that_can_change_data_is_not_registered(self):
        conn = FakeConn({"orders": ORDERS}, writes={"orders"})
        result = qt.register(conn, "G", ["orders"], "alice")
        self.assertEqual(result["registered"], [])
        self.assertEqual(result["failed"], [{"name": "orders", "reason": qt.WRITES_REASON}])
        found = qt.discover(conn, "G", {})
        self.assertEqual(found["matching"], [])
        self.assertEqual(found["skipped"][0]["reason"], qt.WRITES_REASON)

    def test_a_registered_query_that_now_changes_data_is_not_run(self):
        for installed in ({"orders"}, set()):
            with self.subTest(installed=bool(installed)):
                conn = FakeConn({"orders": ORDERS}, installed=installed)
                qt.register(conn, "G", ["orders"], "alice")
                conn.writes = {"orders"}
                conn.calls.clear()
                out = self._run(conn)
                self.assertFalse(out["ok"])
                self.assertIn("can change data", out["summary"])
                self.assertFalse(any(c[0].startswith("run") for c in conn.calls))
                found = qt.discover(conn, "G", qt.load_registered("G"))
                self.assertEqual(found["skipped"][0]["reason"],
                                 f"registered, but {qt.WRITES_REASON}")

    def test_a_query_whose_state_cannot_be_read_is_not_run(self):
        conn = FakeConn({"orders": ORDERS})
        qt.register(conn, "G", ["orders"], "alice")
        conn.calls.clear()
        with mock.patch.object(conn, "getQueryInfo", side_effect=Exception("timeout")):
            out = self._run(conn)
        self.assertFalse(out["ok"])
        self.assertFalse(any(c[0].startswith("run") for c in conn.calls))

    def _run(self, conn):
        tool = qt.registered_query_tools("G")["graphrag__gsql__orders"]
        return tool.fn(SimpleNamespace(conn=conn, emit=lambda m: None),
                       since="2024-01-01", vec=[0.1], v={"id": "1", "type": "P"}, doc="d")

    def test_an_installed_query_that_fails_is_not_reported_as_dropped(self):
        conn = FakeConn({"orders": ORDERS})
        qt.register(conn, "G", ["orders"], "alice")
        conn.run_error = "Vertex 'd' not found (404)"
        out = self._run(conn)
        self.assertFalse(out["ok"])
        self.assertNotIn("no longer exists", out["summary"])
        self.assertFalse(any(c[0] == "runInterpretedQuery" for c in conn.calls))
        self.assertIn("Check the arguments", out["summary"])

    def test_a_large_result_is_cut_and_the_agent_is_told(self):
        conn = FakeConn({"orders": ORDERS})
        qt.register(conn, "G", ["orders"], "alice")
        conn.run_result = [{"row": "x" * 100}] * 1000
        out = self._run(conn)
        self.assertTrue(out["ok"])
        self.assertTrue(out["context"]["truncated"])
        self.assertEqual(len(out["context"]["result"]), qt.MAX_RESULT_CHARS)
        self.assertIn("cut", out["summary"])
        conn.run_result = [{"rows": 3}]
        self.assertFalse(self._run(conn)["context"]["truncated"])

    def test_tool_runs_with_the_callers_connection(self):
        qt.register(FakeConn({"orders": ORDERS}), "G", ["orders"], "alice")
        user_conn = FakeConn({"orders": ORDERS})
        tool = qt.registered_query_tools("G")["graphrag__gsql__orders"]
        out = tool.fn(SimpleNamespace(conn=user_conn, emit=lambda m: None),
                      since="2024-01-01", vec=[0.1], v={"id": "1", "type": "P"}, doc="d")
        self.assertTrue(out["ok"])
        self.assertEqual(user_conn.calls[-1][0], "runInstalledQuery")


class TestLegacyAgentUsesTheStoredList(_StoreTest):
    def test_no_tigergraph_call_to_find_tools(self):
        qt.register(FakeConn({"orders": ORDERS}), "G", ["orders"], "alice")
        conn = FakeConn({"orders": ORDERS})
        with mock.patch.object(qt, "read_descriptions", side_effect=AssertionError("TG call")):
            tools = qt.registered_query_tools("G")
        self.assertIn("graphrag__gsql__orders", tools)
        self.assertEqual(conn.calls, [])
        import inspect
        from agent import agentic_agent
        src = inspect.getsource(agentic_agent)
        self.assertIn("registered_query_tools(self.conn.graphname)", src)
        self.assertNotIn("discover_tagged_query_tools", src)


class TestAdminOnly(unittest.TestCase):
    """Register, unregister, discover and the description writes need a graph admin."""

    def setUp(self):
        from routers import ui
        self.ui = ui
        self.creds = (["public"], SimpleNamespace(username="bob", password="x"))

    def _call(self, fn, **kw):
        with mock.patch.object(self.ui, "_get_user_role_details",
                               return_value=(["public"], {"G": ["querywriter"]}, None)):
            with self.assertRaises(HTTPException) as cm:
                fn(graphname="G", creds=self.creds, **kw)
        return cm.exception

    def test_non_admin_is_refused(self):
        for fn, kw in [
            (self.ui.ui_register_query_tools, {"payload": {"names": ["q"]}}),
            (self.ui.ui_unregister_query_tools, {"payload": {"names": ["q"]}}),
            (self.ui.ui_discover_query_tools, {}),
            (self.ui.ui_save_query_description, {"payload": {"name": "q", "returns": "x", "use_for": "y"}}),
            (self.ui.ui_remove_query_description, {"payload": {"name": "q"}}),
            (self.ui.ui_list_installed_queries, {}),
        ]:
            exc = self._call(fn, **kw)
            self.assertEqual(exc.status_code, 403, fn.__name__)
            self.assertIn("manage its query tools", exc.detail)

    def test_gsql_is_refused_for_an_existing_query(self):
        conn = FakeConn({"orders": ORDERS})
        with mock.patch.object(self.ui, "_require_query_tool_admin"), \
                mock.patch.object(self.ui, "_query_tool_conn", return_value=conn), \
                mock.patch.object(self.ui, "_create_user_query") as create:
            with self.assertRaises(HTTPException) as cm:
                self.ui.ui_save_query_description(
                    graphname="G", creds=self.creds,
                    payload={"name": "orders", "returns": "x", "use_for": "y",
                             "gsql": "PRINT 1;"})
        self.assertEqual(cm.exception.status_code, 400)
        self.assertIn("already exists", cm.exception.detail)
        create.assert_not_called()

    def test_graph_admin_passes_the_role_check(self):
        with mock.patch.object(self.ui, "_get_user_role_details",
                               return_value=(["public"], {"G": ["admin"]}, None)):
            self.ui._require_query_tool_admin(self.creds[1], "G")


class TestNamesAndOwnQueries(_StoreTest):
    def test_a_long_query_name_is_skipped_with_its_reason(self):
        long_name = "q" * (qt.MAX_QUERY_NAME + 1)
        conn = FakeConn({long_name: ORDERS})
        result = qt.register(conn, "G", [long_name], "alice")
        self.assertEqual(result["registered"], [])
        self.assertIn("longer than", result["failed"][0]["reason"])
        self.assertEqual(qt.MAX_QUERY_NAME + len(qt.TOOL_PREFIX), 64)

    def test_graphrag_queries_are_not_offered(self):
        own = sorted(qt.graphrag_query_names())
        self.assertIn("GraphRAG_Hybrid_Search_Display", own)
        conn = FakeConn({"orders": ORDERS, "StreamIds": ORDERS})
        found = qt.discover(conn, "G", {})
        names = [m["name"] for m in found["matching"]] + [s["name"] for s in found["skipped"]]
        self.assertEqual(names, ["orders"])
        result = qt.register(conn, "G", ["StreamIds"], "alice")
        self.assertEqual(result["registered"], [])
        self.assertIn("GraphRAG installs", result["failed"][0]["reason"])

    def test_register_keeps_a_change_saved_meanwhile(self):
        conn = FakeConn({"orders": ORDERS, "other": ORDERS})
        qt.register(conn, "G", ["other"], "alice")
        read = qt.read_descriptions

        def unregister_meanwhile(*args, **kwargs):
            qt.unregister("G", ["other"])
            return read(*args, **kwargs)

        with mock.patch.object(qt, "read_descriptions", side_effect=unregister_meanwhile):
            qt.register(conn, "G", ["orders"], "bob")
        self.assertEqual(sorted(qt.load_registered("G")), ["orders"])


class TestPromptRules(unittest.TestCase):
    def test_rules_only_with_registered_tools(self):
        self.assertFalse(qt.has_registered_tools(SimpleNamespace(external_tools={"mcp__x": 1})))
        self.assertTrue(qt.has_registered_tools(SimpleNamespace(external_tools={"graphrag__gsql__q": 1})))
        self.assertFalse(qt.has_registered_tools(SimpleNamespace()))

    def test_shared_prompts_do_not_name_registered_tools(self):
        from common.llm_services import base_llm
        for name in ("_AGENTIC_AGENT_SYSTEM", "_AGENTIC_AGENT_USER_DEFAULT",
                     "_AGENTIC_PLANNER_SYSTEM", "_AGENTIC_PLANNER_USER_DEFAULT"):
            self.assertNotIn("graphrag__gsql__", getattr(base_llm.LLM_Model, name), name)


class TestNewQueryInstallsInTheBackground(unittest.TestCase):
    def setUp(self):
        from routers import ui
        self.ui = ui
        self.creds = (["public"], SimpleNamespace(username="bob", password="x"))
        ui._query_installs.clear()
        self.addCleanup(ui._query_installs.clear)

    def _save(self, conn, create=None, **extra):
        payload = {"name": "orders", "returns": "x", "use_for": "y", "gsql": "PRINT 1;", **extra}
        with mock.patch.object(self.ui, "_require_query_tool_admin"), \
                mock.patch.object(self.ui, "_query_tool_conn", return_value=conn), \
                mock.patch.object(self.ui, "_create_user_query", side_effect=create):
            return self.ui.ui_save_query_description(graphname="G", creds=self.creds, payload=payload)

    def _status(self, conn):
        with mock.patch.object(self.ui, "_require_query_tool_admin"), \
                mock.patch.object(self.ui, "_query_tool_conn", return_value=conn):
            return self.ui.ui_query_install_status(graphname="G", query_name="orders", creds=self.creds)

    def test_a_new_query_is_created_without_installing_by_default(self):
        with mock.patch.object(qt, "write_description") as write, \
                mock.patch.object(self.ui, "_install_query") as install:
            out = self._save(FakeConn({}))
        self.assertEqual(out["status"], "not_installed")
        write.assert_called_once()
        install.assert_not_called()
        self.assertNotIn(("G", "orders"), self.ui._query_installs)

    def test_the_description_is_saved_before_the_install_starts(self):
        order = []
        with mock.patch.object(qt, "write_description", side_effect=lambda *a, **k: order.append("describe")), \
                mock.patch.object(self.ui, "_install_query", side_effect=lambda *a, **k: order.append("install")):
            out = self._save(FakeConn({}), create=lambda *a, **k: order.append("create"), install=True)
            for _ in range(100):
                if "install" in order:
                    break
                time.sleep(0.01)
        self.assertEqual(out["status"], "installing")
        self.assertEqual(order, ["create", "describe", "install"])
        self.assertEqual(self._status(FakeConn({}, created={"orders"}, installed=set()))["status"], "installing")

    def test_a_save_does_not_wait_for_the_install(self):
        release = threading.Event()
        with mock.patch.object(qt, "write_description"), \
                mock.patch.object(self.ui, "_install_query", side_effect=lambda *a, **k: release.wait(5)):
            started = time.time()
            out = self._save(FakeConn({}), install=True)
            release.set()
        self.assertEqual(out["status"], "installing")
        self.assertLess(time.time() - started, 2)

    def test_a_failed_install_is_reported(self):
        self.ui._query_installs[("G", "orders")] = {"status": "installing"}
        with mock.patch("common.db.query_install.install_query_set", side_effect=Exception("boom")):
            self.ui._install_query(FakeConn({}), "G", "orders")
        state = self._status(FakeConn({}, created={"orders"}, installed=set()))
        self.assertEqual(state["status"], "failed")
        self.assertIn("boom", state["error"])

    def test_a_second_save_of_the_same_new_query_is_refused(self):
        inner = {}

        def create(*args, **kwargs):
            # A second request arrives while the first one creates the query.
            try:
                self._save(FakeConn({}))
            except HTTPException as exc:
                inner["status"] = exc.status_code

        with mock.patch.object(qt, "write_description"), \
                mock.patch.object(self.ui, "_install_query"):
            self._save(FakeConn({}), create=create, install=True)
        self.assertEqual(inner.get("status"), 409)

    def test_a_failed_create_can_be_saved_again(self):
        def create(*args, **kwargs):
            raise HTTPException(status_code=400, detail="bad GSQL")

        with self.assertRaises(HTTPException) as ctx:
            self._save(FakeConn({}), create=create, install=True)
        self.assertEqual(ctx.exception.detail, "bad GSQL")
        self.assertNotIn(("G", "orders"), self.ui._query_installs)

    def test_a_slow_create_goes_on_in_the_background(self):
        # TigerGraph creates a query only after another install ends.
        release = threading.Event()
        with mock.patch.object(self.ui, "CREATE_WAIT_SECONDS", 0.05), \
                mock.patch.object(qt, "write_description") as write:
            out = self._save(FakeConn({}), create=lambda *a, **k: release.wait(5))
            self.assertEqual(out["status"], "creating")
            self.assertEqual(self._status(FakeConn({}))["status"], "creating")
            with self.assertRaises(HTTPException) as ctx:
                self._save(FakeConn({}))
            self.assertEqual(ctx.exception.status_code, 409)
            release.set()
            for _ in range(100):
                if ("G", "orders") not in self.ui._query_installs:
                    break
                time.sleep(0.01)
        write.assert_called_once()
        self.assertEqual(self._status(FakeConn({}, created={"orders"}, installed=set()))["status"],
                         "not_installed")

    def test_a_slow_create_that_fails_is_reported_once(self):
        release = threading.Event()

        def create(*args, **kwargs):
            release.wait(5)
            raise HTTPException(status_code=400, detail="bad GSQL")

        with mock.patch.object(self.ui, "CREATE_WAIT_SECONDS", 0.05):
            self.assertEqual(self._save(FakeConn({}), create=create)["status"], "creating")
            release.set()
            for _ in range(100):
                if self.ui._query_installs.get(("G", "orders"), {}).get("status") == "create_failed":
                    break
                time.sleep(0.01)
        state = self._status(FakeConn({}))
        self.assertEqual((state["status"], state["error"]), ("create_failed", "bad GSQL"))
        self.assertEqual(self._status(FakeConn({}))["status"], "missing")

    def test_the_state_comes_from_tigergraph(self):
        self.assertEqual(self._status(FakeConn({"orders": ORDERS}))["status"], "done")
        self.assertEqual(self._status(FakeConn({}, created={"orders"}, installed=set(),
                                               installing={"orders"}))["status"], "installing")
        self.assertEqual(self._status(FakeConn({}, created={"orders"}, installed=set()))["status"],
                         "not_installed")
        self.assertEqual(self._status(FakeConn({}))["status"], "missing")

    def test_an_existing_query_can_be_installed(self):
        conn = FakeConn({}, created={"orders"}, installed=set())
        with mock.patch.object(self.ui, "_require_query_tool_admin"), \
                mock.patch.object(self.ui, "_query_tool_conn", return_value=conn), \
                mock.patch.object(self.ui.threading, "Thread") as thread:
            out = self.ui.ui_install_query(graphname="G", query_name="orders", creds=self.creds)
            again = self.ui.ui_install_query(graphname="G", query_name="orders", creds=self.creds)
        self.assertEqual(out["status"], "installing")
        self.assertEqual(again["status"], "installing")
        self.assertEqual(thread.call_count, 1)


class TestToolsSavedBeforeTheLimits(_StoreTest):
    def _store(self, names):
        qt.save_registered("G", {n: {"query": n, "description": "d", "params": []} for n in names})

    def test_agents_do_not_get_them(self):
        long_name = "q" * (qt.MAX_QUERY_NAME + 1)
        self._store(["orders", "StreamIds", long_name])
        self.assertEqual(sorted(qt.registered_query_tools("G")), [qt.tool_name_for("orders")])

    def test_discover_lists_them_with_the_reason(self):
        self._store(["StreamIds"])
        found = qt.discover(FakeConn({"orders": ORDERS, "StreamIds": ORDERS}), "G", qt.load_registered("G"))
        self.assertEqual(found["missing"], [{"name": "StreamIds", "reason": "GraphRAG installs this query itself"}])


class TestAgentsGetTheRules(unittest.TestCase):
    def _ctx(self, tools):
        from tools.tool_registry import ToolSpec
        specs = {n: ToolSpec(name=n, description="d", args_schema_json={"type": "object", "properties": {}},
                             fn=lambda ctx, **kw: None) for n in tools}
        return SimpleNamespace(external_tools=specs, graphrag_cfg={}, emit=lambda *a, **k: None)

    def _planner_prompt(self, tools):
        from agent import agentic_planner as ap
        from common.llm_services import base_llm
        from common.py_schemas import Plan, PlanStep
        seen = {}

        def invoke(messages, schema_cls, **kw):
            seen["system"] = messages[0][1]
            return Plan(steps=[PlanStep(id="A", kind="answer", tool="")])

        llm = SimpleNamespace(agentic_planner_prompt=base_llm.LLM_Model._AGENTIC_PLANNER_SYSTEM,
                              config={}, invoke_structured=invoke)
        ap.plan_question(llm, "q", [], ctx=self._ctx(tools))
        return seen["system"]

    def _react_prompt(self, tools):
        from agent import agentic_react as ar
        seen = {}

        class Stop(Exception):
            pass

        def system_message(content):
            seen["system"] = content
            raise Stop()

        llm = SimpleNamespace(agentic_agent_prompt="sys", get_user_portion=lambda name: "")
        with mock.patch.object(ar, "SystemMessage", side_effect=system_message):
            with self.assertRaises(Stop):
                ar.run_react(self._ctx(tools), llm, "q")
        return seen["system"]

    def test_planner(self):
        without = self._planner_prompt(["mcp__x"])
        self.assertNotIn("REGISTERED (", without)
        with_tools = self._planner_prompt(["graphrag__gsql__orders"])
        kinds = with_tools.split(qt.PLANNER_KINDS_HEADER, 1)[1].split("\n\n", 1)[0]
        self.assertIn("- REGISTERED (graphrag__gsql__*)", kinds)
        self.assertIn("## Registered query tools", with_tools)

    def test_react(self):
        self.assertNotIn("## Registered query tools", self._react_prompt(["mcp__x"]))
        self.assertIn("## Registered query tools", self._react_prompt(["graphrag__gsql__orders"]))


if __name__ == "__main__":
    unittest.main()
