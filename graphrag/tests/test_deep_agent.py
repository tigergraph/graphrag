"""Unit tests for the Deep Agent chat engine (deep_agent package).

A scripted, tool-calling fake chat model drives the real Deep Agent graph
(LangGraph + deepagents middleware) against in-memory STM/LTM backends and
fake TigerGraph / GraphRAG tool layers, so no LLM, database or server config
is needed.
"""
import json
import os
import sys
import types
import unittest
from unittest import mock
from types import SimpleNamespace

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from deep_agent import memory as mem
from deep_agent.agent import (
    DeepGraphRAGAgent,
    connector_guidance,
    guidance_question,
    history_messages,
    message_thought,
    with_thinking,
)
from deep_agent import prompts, settings
from deep_agent.settings import memory_settings, use_deep_agent
from deep_agent.tools import ToolEnv, build_tools, query_is_runnable


# --------------------------------------------------------------- fakes

class ScriptedModel(GenericFakeChatModel):
    """Replays scripted AI messages and records the prompts it was given."""

    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        type(self).seen.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def call(name, args, cid):
    return {"name": name, "args": args, "id": cid, "type": "tool_call"}


def answer(text, citations=(), answered=True, cid="final"):
    return AIMessage(content="", tool_calls=[call(
        "DeepAgentAnswer",
        {"answer": text, "citations": list(citations), "answered_question": answered}, cid)])


class FakeConn:
    graphname = "TestGraph"
    username = "alice"
    auth_mode = "pwd"

    def __init__(self):
        self.calls = []

    def getVertexCount(self, vertex_type, where=""):
        self.calls.append(("getVertexCount", vertex_type, where))
        return {"Person": 3} if vertex_type == "*" else 3

    def getEndpoints(self, dynamic=True):
        read = {"graphUpdate": False, "createDataList": {}, "updateDataList": {}, "deleteDataList": {}}
        write = {"graphUpdate": True, "updateDataList": {"Customer": ["status"]}}
        return {"GET /query/TestGraph/top_customers": read,
                "POST /query/TestGraph/graphrag_delete_all_communities": write,
                "GET /query/TestGraph/setStatus": write,
                "GET /query/TestGraph/no_metadata": {},
                "GET /query/Other/foreign": read}

    def getVertices(self, vertex_type, select="", where="", limit=None, sort=""):
        self.calls.append(("getVertices", vertex_type, select, where, sort))
        return [{"v_id": "a"}]

    def getEdges(self, source_type, source_id, edgeType="", targetVertexType="", where="", limit=None):
        self.calls.append(("getEdges", source_type, source_id, edgeType, targetVertexType, where))
        return [{"to_id": "b"}]

    def getQueryDescription(self, names):
        return [{"queryName": n, "description": "d", "parameters": []} for n in names]

    def runInstalledQuery(self, name, params=None):
        self.calls.append(("runInstalledQuery", name, params))
        return [{"rows": [1, 2]}]


def fake_graphrag_tools_module():
    """Stand-in for tools.graphrag_tools (which needs the server config)."""
    mod = types.ModuleType("tools.graphrag_tools")

    def search(ctx, question, **kw):
        return {"ok": True, "summary": "1 chunk",
                "context": {"function_call": "x", "result": {"final_retrieval": {
                    "doc1_chunk_0": f"Passage about {question}"}}}}

    mod.hybrid_search = mod.similarity_search = mod.contextual_search = mod.community_search = search
    mod.get_schema = lambda ctx: {"ok": True, "summary": "schema", "context": {
        "schema_rep": "Person(name)", "vertex_types": ["Person"], "edge_types": [], "schema_version": 1}}
    mod.structural_retrieve = lambda ctx, q: {"ok": True, "summary": "1 row",
                                              "context": {"result": [{"n": 3}]}, "query": "getVertexCount('Person')"}
    # record_comments is offered only on graphs with comment edges.
    mod.record_comments_available = lambda ctx: bool(getattr(ctx, "has_comments", False))
    mod.record_comments = lambda ctx, record_type, record_id, max_comments=None: {
        "ok": True, "summary": "1 comment(s)",
        "context": {"comments": [{"id": "c1", "text": "Restarted the service."}]}}
    pkg = types.ModuleType("tools")
    pkg.graphrag_tools = mod
    pkg.__path__ = []
    return {"tools": pkg, "tools.graphrag_tools": mod}


class _Base(unittest.TestCase):
    def setUp(self):
        self._saved = {k: sys.modules.get(k) for k in ("tools", "tools.graphrag_tools")}
        sys.modules.update(fake_graphrag_tools_module())
        mem.reset_backends_for_tests(mem._memory_backends())
        ScriptedModel.seen = []
        # Encryption keys of SQLite memory go to a temporary folder.
        import tempfile
        import data_encryption
        self._enc_dir = tempfile.TemporaryDirectory()
        enc = data_encryption.register(data_encryption.EncryptionManager(
            os.path.join(self._enc_dir.name, "configs")))
        enc.schedule = enc.run_sweep
        data_encryption.set_manager_for_tests(enc)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        mem.close_backends()
        mem.reset_backends_for_tests(None)
        import data_encryption
        data_encryption.set_manager_for_tests(None)
        self._enc_dir.cleanup()

    def make_agent(self, script, conversation_id="c1", user="alice", conn=None, cfg=None):
        conn = conn or FakeConn()
        llm = SimpleNamespace(llm=ScriptedModel(messages=iter(script)), config={},
                              get_user_portion=lambda name: "")
        agent = DeepGraphRAGAgent(
            llm, conn, SimpleNamespace(model_name="emb"), SimpleNamespace(conn=conn),
            conversation_id=conversation_id, user=user, ws=object(),
            graphrag_cfg=cfg if cfg is not None else {"deep_agent": {"subagents": False}},
        )
        agent._graph_tool_context = lambda convo: SimpleNamespace(conn=conn, emit=lambda m: None)
        agent._external_tools = lambda ctx: {}
        return agent


# --------------------------------------------------------------- tests

class TestDeepAgentRun(_Base):
    def test_tool_call_then_structured_answer(self):
        agent = self.make_agent([
            AIMessage(content="", tool_calls=[call("hybrid_search", {"query": "Acme revenue"}, "t1")]),
            answer("Acme earned $5M [doc1_chunk_0].", ["doc1_chunk_0"]),
        ])
        resp = agent.question_for_agent("What did Acme earn?")
        self.assertEqual(resp.natural_language_response, "Acme earned $5M [doc1_chunk_0].")
        self.assertTrue(resp.answered_question)
        self.assertEqual(resp.response_type, "deep_agent")
        qs = resp.query_sources
        self.assertEqual(qs["engine"], "deep_agent")
        self.assertEqual(qs["citations"], ["doc1_chunk_0"])
        self.assertEqual(qs["retrieved_citations"], ["doc1_chunk_0"])
        self.assertTrue(qs["reasoning"][0].startswith("* doc1_chunk_0"))
        self.assertEqual(qs["agent_steps"][0]["node"], "1: hybrid_search")
        self.assertEqual(qs["agent_steps"][-1]["kind"], "answer")
        # The tool result reached the model as the next observation.
        tool_msgs = [m for m in ScriptedModel.seen[-1] if m.type == "tool"]
        self.assertIn("Passage about Acme revenue", tool_msgs[0].content)
        # Progress reached the UI queue, ending with DONE.
        items = []
        while (i := agent.q.pop()) is not None:
            items.append(i)
        self.assertIn("Searching the documents", items)
        self.assertEqual(items[-1], "DONE")

    def test_each_step_shows_what_the_model_thought_before_the_call(self):
        agent = self.make_agent([
            AIMessage(content=[{"type": "thinking", "thinking": "Find the passages on Acme first."}],
                      tool_calls=[call("hybrid_search", {"query": "Acme revenue"}, "t1")]),
            AIMessage(content="The first search had no year; searching again with 2024.",
                      tool_calls=[call("hybrid_search", {"query": "Acme revenue 2024"}, "t2")]),
            answer("Acme earned $5M [doc1_chunk_0].", ["doc1_chunk_0"]),
        ])
        steps = agent.question_for_agent("What did Acme earn?").query_sources["agent_steps"]
        self.assertEqual([s["node"] for s in steps], ["1: hybrid_search", "2: hybrid_search", "3: answer"])
        self.assertEqual(steps[0]["thought"], "Find the passages on Acme first.")
        self.assertEqual(steps[1]["thought"], "The first search had no year; searching again with 2024.")
        self.assertNotIn("thought", steps[2])

    def test_image_links_in_the_answer_are_rewritten(self):
        agent = self.make_agent([answer("Sales rose. ![Sales chart](tg://report_pdf_image_1)")])
        resp = agent.question_for_agent("Show the sales chart.")
        self.assertIn("![Sales chart](/ui/image_vertex/TestGraph/report_pdf_image_1)",
                      resp.natural_language_response)
        self.assertNotIn("tg://", resp.natural_language_response)

    def test_tigergraph_tool_runs_on_user_connection(self):
        conn = FakeConn()
        agent = self.make_agent([
            AIMessage(content="", tool_calls=[call("get_vertex_count", {"vertex_type": "Person"}, "t1")]),
            answer("There are 3 people."),
        ], conn=conn)
        resp = agent.question_for_agent("How many people?")
        self.assertEqual(conn.calls, [("getVertexCount", "Person", "")])
        self.assertEqual(resp.natural_language_response, "There are 3 people.")

    def test_short_term_memory_continues_thread(self):
        self.make_agent([answer("Hi Alice!")]).question_for_agent("Hello, I'm Alice")
        ScriptedModel.seen = []
        self.make_agent([answer("You are Alice.")]).question_for_agent("Who am I?")
        texts = [str(m.content) for m in ScriptedModel.seen[0]]
        self.assertTrue(any("Hello, I'm Alice" in t for t in texts))
        self.assertTrue(any("Hi Alice!" in t for t in texts))

    def test_threads_are_isolated_by_user_and_conversation(self):
        self.make_agent([answer("noted")]).question_for_agent("secret plan")
        ScriptedModel.seen = []
        self.make_agent([answer("no")], user="bob").question_for_agent("what was said?")
        self.make_agent([answer("no")], conversation_id="c2").question_for_agent("what was said?")
        for prompt in ScriptedModel.seen:
            self.assertFalse(any("secret plan" in str(m.content) for m in prompt))

    def test_history_seeds_a_new_thread_only(self):
        hist = [{"query": "Q1", "response": "A1"}]
        self.make_agent([answer("ok")]).question_for_agent("Q2", hist)
        ScriptedModel.seen = []
        self.make_agent([answer("ok")]).question_for_agent("Q3", hist)
        texts = [str(m.content) for m in ScriptedModel.seen[0]]
        self.assertEqual(sum("Q1" == t for t in texts), 1)   # not seeded twice
        self.assertEqual([m.content for m in history_messages(hist)], ["Q1", "A1"])

    def test_long_term_memory_persists_across_conversations(self):
        self.make_agent([
            AIMessage(content="", tool_calls=[call("write_file", {
                "file_path": "/memories/AGENTS.md", "content": "- Prefers answers in bullet points"}, "w1")]),
            answer("I'll remember that."),
        ]).question_for_agent("Always answer in bullet points")
        self.assertIn("bullet points", mem.read_memory("TestGraph", "alice", "/memories/AGENTS.md"))
        self.assertEqual([m["path"] for m in mem.list_memories("TestGraph", "alice")], ["/memories/AGENTS.md"])

        ScriptedModel.seen = []
        self.make_agent([answer("ok")], conversation_id="c-new").question_for_agent("hi")
        system = " ".join(str(m.content) for m in ScriptedModel.seen[0] if isinstance(m, SystemMessage))
        self.assertIn("Prefers answers in bullet points", system)

        # Another user does not see it.
        ScriptedModel.seen = []
        self.make_agent([answer("ok")], user="bob").question_for_agent("hi")
        system = " ".join(str(m.content) for m in ScriptedModel.seen[0] if isinstance(m, SystemMessage))
        self.assertNotIn("bullet points", system)

    def test_token_connection_gets_no_persistent_memory(self):
        conn = FakeConn()
        conn.auth_mode = "token"
        agent = self.make_agent([answer("ok")], user=None, conn=conn)
        self.assertIsNone(agent.user)
        self.assertIsNone(agent.conversation_id)
        resp = agent.question_for_agent("hi")
        self.assertIsNone(resp.query_sources["thread_id"])
        self.assertEqual(mem.list_threads("TestGraph", "tigergraph"), [])
        system = " ".join(str(m.content) for m in ScriptedModel.seen[0] if isinstance(m, SystemMessage))
        self.assertNotIn("/memories/AGENTS.md is loaded", system)

    def test_answer_is_from_this_turn_not_the_previous_one(self):
        self.make_agent([answer("first answer")]).question_for_agent("q1")
        resp = self.make_agent([AIMessage(content="second answer")]).question_for_agent("q2")
        self.assertEqual(resp.natural_language_response, "second answer")

    def test_unknown_or_sentinel_user_gets_no_memory(self):
        for user in ("", "__GSQL__secret", "__graphrag_token__"):
            agent = self.make_agent([answer("ok")], user=user)
            self.assertIsNone(agent.user)
            self.assertIsNone(agent.conversation_id)
        conn = FakeConn()
        conn.username = "__GSQL__secret"
        self.assertIsNone(self.make_agent([answer("ok")], user=None, conn=conn).user)
        self.assertEqual(self.make_agent([answer("ok")], user=None).user, "alice")

    def test_plain_text_final_message_is_accepted(self):
        resp = self.make_agent([AIMessage(content="Hello there")]).question_for_agent("hi")
        self.assertEqual(resp.natural_language_response, "Hello there")


class TestSubagents(_Base):
    def test_delegates_to_document_researcher(self):
        agent = self.make_agent([
            AIMessage(content="", tool_calls=[call("task", {
                "description": "Find Acme revenue in the documents",
                "subagent_type": "document-researcher"}, "t1")]),
            # subagent turn(s), same scripted model
            AIMessage(content="", tool_calls=[call("hybrid_search", {"query": "Acme revenue"}, "s1")]),
            AIMessage(content="Acme earned $5M (doc1_chunk_0)."),
            answer("Acme earned $5M.", ["doc1_chunk_0"]),
        ], cfg={})
        resp = agent.question_for_agent("What did Acme earn?")
        self.assertEqual(resp.natural_language_response, "Acme earned $5M.")
        self.assertEqual([s["node"] for s in resp.query_sources["agent_steps"]],
                         ["1: hybrid_search", "2: answer"])
        self.assertEqual(resp.query_sources["retrieved_citations"], ["doc1_chunk_0"])
        # Evaluators and the table view read the passage text from final_retrieval.
        self.assertEqual(list(resp.query_sources["result"]["final_retrieval"]), ["doc1_chunk_0"])


class TestRouter(_Base):
    def test_thread_and_memory_routes(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import importlib.util
        import os
        # Load the router module alone: the routers package imports every
        # router and their full dependency set.
        path = os.path.join(os.path.dirname(__file__), "..", "app", "routers", "deep_agent.py")
        spec = importlib.util.spec_from_file_location("deep_agent_router_under_test", path)
        r = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(r)

        r._access = lambda request, graphname: (FakeConn(), "alice")
        app = FastAPI()
        app.include_router(r.router)
        client = TestClient(app)

        self.make_agent([answer("Hi!")], conversation_id="conv9").question_for_agent("Hello")
        threads = client.get("/TestGraph/agent/threads").json()["threads"]
        with mock.patch("common.config.get_graphrag_config", return_value={"keyword_search": True}):
            listed = [t["name"] for t in client.get("/TestGraph/agent/tools").json()["graphrag"]]
        self.assertIn("keyword_search", listed)
        self.assertEqual([t["conversation_id"] for t in threads], ["conv9"])
        msgs = client.get("/TestGraph/agent/threads/conv9").json()["messages"]
        self.assertEqual(msgs[0], {"type": "human", "content": "Hello"})
        self.assertEqual(client.get("/TestGraph/agent/threads/nope").status_code, 404)

        self.assertEqual(client.put("/TestGraph/agent/memories/AGENTS.md",
                                    json={"content": "- likes tables"}).json()["path"],
                         "/memories/AGENTS.md")
        self.assertEqual(client.get("/TestGraph/agent/memories/AGENTS.md").json()["content"],
                         "- likes tables")
        self.assertEqual(len(client.get("/TestGraph/agent/memories").json()["memories"]), 1)
        self.assertEqual(client.delete("/TestGraph/agent/memories/AGENTS.md").status_code, 200)
        self.assertEqual(client.delete("/TestGraph/agent/threads/conv9").status_code, 200)
        self.assertEqual(client.get("/TestGraph/agent/threads").json()["threads"], [])

        r._access = lambda request, graphname: (FakeConn(), None)
        self.assertEqual(client.get("/TestGraph/agent/memories").status_code, 400)


class TestConnectorGuidance(_Base):
    def test_connector_rules_go_into_the_main_and_analyst_prompts(self):
        rules = connector_guidance("How many Jira issues were created in March 2025?")
        self.assertIn("## Connector guidance", rules)
        self.assertIn("## Jira guidance", rules)
        self.assertIn("## Jira query guidance", rules)
        self.assertIn("## Jira answer guidance", rules)
        main = prompts.main_prompt("g", "2026-01-01", False, connector_guidance=rules)
        self.assertLess(main.index("## Connector guidance"), main.index("## Answer\n"))
        self.assertIn("## Jira guidance", prompts.graph_analyst_prompt("g", False, connector_guidance=rules))
        self.assertNotIn("Connector guidance", prompts.main_prompt("g", "2026-01-01", False))

    def test_a_general_question_gets_no_connector_rules(self):
        self.assertEqual(connector_guidance("What is our refund policy?"), "")
        self.assertEqual(connector_guidance(""), "")

    def test_guidance_is_chosen_with_the_earlier_questions(self):
        convo = [{"query": "Summarize ABC-101.", "response": "..."}]
        text = guidance_question("And its comments?", convo)
        self.assertEqual(text, "Summarize ABC-101.\nAnd its comments?")
        prior = [HumanMessage(content="Summarize ABC-101."), AIMessage(content="...")]
        self.assertEqual(guidance_question("And its comments?", None, prior), text)
        self.assertEqual(guidance_question("Hi"), "Hi")

    def test_query_graph_chooses_query_guidance_from_the_users_question(self):
        from connectors.prompt_selection import selection_text

        seen = {}

        def retrieve(ctx, question):
            seen["text"] = selection_text(question)
            return {"ok": True, "summary": "graph query returned 1 row", "context": {"result": [1]}}

        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()),
                      user_question="How many Jira issues were created in March 2025?")
        tool = {t.name: t for t in build_tools(env)["graphrag"]}["query_graph"]
        with mock.patch("tools.graphrag_tools.structural_retrieve", retrieve):
            tool.invoke({"question": "Count JiraIssue vertices by project_key"})
        self.assertEqual(
            seen["text"],
            "How many Jira issues were created in March 2025?\n"
            "Count JiraIssue vertices by project_key",
        )
        # Outside the tool call only the given question is used.
        self.assertEqual(selection_text("Count JiraIssue vertices"), "Count JiraIssue vertices")


class TestCypherRowCount(_Base):
    def test_run_cypher_query_reports_how_many_rows_it_returned(self):
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()), use_cypher=True)
        tool = {t.name: t for t in build_tools(env)["tigergraph"]}["run_cypher_query"]
        rows = [{"T": [{"k": "ABC-1"}, {"k": "ABC-2"}, {"k": "ABC-3"}]}]
        with mock.patch("tools.generate_cypher.check_cypher", return_value=[]), \
                mock.patch("tools.generate_cypher.run_cypher", return_value=rows):
            out = json.loads(tool.invoke({"cypher": "MATCH (i:Issue) RETURN i.k"}))
        self.assertTrue(out["summary"].startswith("the query returned 3 rows"), out["summary"])


class TestTools(_Base):
    def test_quoted_words_no_result_contains_mean_not_covered(self):
        p = prompts.main_prompt("g", "2026-01-01", False)
        self.assertIn("search once more with those exact words", p)
        self.assertIn("placeholders such as <node>", p)

    def test_tool_catalog(self):
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()), use_cypher=True)
        groups = build_tools(env)
        names = {f: [t.name for t in ts] for f, ts in groups.items()}
        self.assertEqual(names["graphrag"], ["get_graph_schema", "query_graph", "hybrid_search",
                                             "similarity_search", "contextual_search", "community_search"])
        self.assertIn("run_cypher_query", names["tigergraph"])
        self.assertIn("run_installed_query", names["tigergraph"])
        env2 = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()), allow_installed_queries=False)
        self.assertNotIn("run_installed_query", [t.name for t in build_tools(env2)["tigergraph"]])

    def test_record_comments_only_on_graphs_with_comment_edges(self):
        off = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn(), graphrag_cfg={}))
        self.assertNotIn("record_comments", [t.name for t in build_tools(off)["graphrag"]])
        on = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn(), graphrag_cfg={}, has_comments=True))
        tool = next(t for t in build_tools(on)["graphrag"] if t.name == "record_comments")
        out = json.loads(tool.invoke({"record_type": "ZendeskTicket", "record_id": "t1"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["comments"][0]["text"], "Restarted the service.")

    def test_keyword_search_only_when_turned_on_for_the_graph(self):
        off = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn(), graphrag_cfg={}))
        self.assertNotIn("keyword_search", [t.name for t in build_tools(off)["graphrag"]])
        on = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn(),
                                               graphrag_cfg={"keyword_search": True}))
        self.assertIn("keyword_search", [t.name for t in build_tools(on)["graphrag"]])
        self.assertIn("keyword_search", prompts.main_prompt("g", "2026-01-01", False,
                                                            keyword_search=True))
        self.assertNotIn("keyword_search", prompts.main_prompt("g", "2026-01-01", False))
        # keyword_search is one tool among the others; no rule makes it go first.
        on_prompt = prompts.main_prompt("g", "2026-01-01", False, keyword_search=True)
        self.assertNotIn("keyword_search first", on_prompt)
        researcher = prompts.document_researcher_prompt("g", keyword_search=True)
        self.assertIn("keyword_search", researcher)
        self.assertNotIn("keyword_search first", researcher)
        self.assertNotIn("keyword_search", prompts.document_researcher_prompt("g"))

    def test_keyword_search_shows_missing_words_not_a_strength(self):
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn(),
                                               graphrag_cfg={"keyword_search": True}))
        tool = next(t for t in build_tools(env)["graphrag"] if t.name == "keyword_search")
        out = {"ok": True, "summary": "BM25_Keyword_Search returned 1 chunk(s)",
               "context": {"function_call": "BM25_Keyword_Search", "result": {
                   "final_retrieval": {"d_chunk_1": ["text"]},
                   "keyword_match": {"missing_terms": ["escrow"], "text": "x"}}}}
        with mock.patch("tools.graphrag_tools.keyword_search", return_value=out, create=True):
            view = str(tool.invoke({"query": "state aid escrow"}))
        self.assertIn("escrow", view)
        self.assertNotIn("strength", view)
        self.assertNotIn("coverage", view)

    def test_quoted_words_in_no_passage_mean_not_covered(self):
        on = prompts.main_prompt("g", "2026-01-01", False, keyword_search=True)
        self.assertIn("no passage in the knowledge graph contains a distinctive word", on)
        self.assertIn("placeholders such as <node>", on)
        off = prompts.main_prompt("g", "2026-01-01", False)
        self.assertNotIn("no passage in the knowledge graph contains", off)
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn(),
                                               graphrag_cfg={"keyword_search": True}))
        tool = next(t for t in build_tools(env)["graphrag"] if t.name == "keyword_search")
        out = {"ok": True, "summary": "BM25_Keyword_Search returned 1 chunk(s)",
               "context": {"function_call": "BM25_Keyword_Search", "result": {
                   "final_retrieval": {"d_chunk_1": ["text"]},
                   "keyword_match": {"absent_terms": ["syssh.dial"], "missing_terms": [],
                                     "text": "x"}}}}
        with mock.patch("tools.graphrag_tools.keyword_search", return_value=out, create=True):
            view = str(tool.invoke({"query": "sysSsh.Dial handshake"}))
        self.assertIn("words_in_no_passage", view)
        self.assertIn("syssh.dial", view)

    def test_deep_agent_hybrid_search_adds_no_keyword_matches(self):
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn(),
                                               graphrag_cfg={"keyword_search": True}))
        hybrid = next(t for t in build_tools(env)["graphrag"] if t.name == "hybrid_search")
        with mock.patch("tools.graphrag_tools.hybrid_search",
                        return_value={"ok": True, "summary": "", "context": None}) as hs:
            hybrid.invoke({"query": "q"})
        self.assertIs(hs.call_args.kwargs["keyword_matches"], False)

    def test_installed_queries_exclude_graphrag_internal_and_mutating(self):
        self.assertFalse(query_is_runnable("graphrag_delete_all_communities", ["*"]))
        self.assertFalse(query_is_runnable("StreamIds", ["*"]))
        self.assertFalse(query_is_runnable("delete_customer", ["*"]))
        self.assertTrue(query_is_runnable("top_customers", ["*"]))
        self.assertFalse(query_is_runnable("top_customers", ["report_*"]))

        conn = FakeConn()
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=conn))
        tools = {t.name: t for t in build_tools(env)["tigergraph"]}
        listed = json.loads(tools["list_installed_queries"].invoke({}))
        self.assertEqual([q["name"] for q in listed["queries"]], ["top_customers"])
        out = json.loads(tools["run_installed_query"].invoke(
            {"query_name": "graphrag_delete_all_communities", "params": {}}))
        self.assertFalse(out["ok"])
        self.assertEqual(conn.calls, [])

    def test_installed_queries_that_write_are_not_listed_or_run(self):
        conn = FakeConn()
        tools = {t.name: t for t in build_tools(ToolEnv(graph_ctx=SimpleNamespace(conn=conn)))["tigergraph"]}
        listed = json.loads(tools["list_installed_queries"].invoke({}))
        self.assertEqual([q["name"] for q in listed["queries"]], ["top_customers"])
        # A name that does not look like a write, run by name anyway; and a
        # query TigerGraph says nothing about.
        for name in ("setStatus", "no_metadata"):
            out = json.loads(tools["run_installed_query"].invoke({"query_name": name, "params": {}}))
            self.assertFalse(out["ok"], name)
        self.assertEqual(conn.calls, [])
        out = json.loads(tools["run_installed_query"].invoke({"query_name": "top_customers", "params": {}}))
        self.assertTrue(out["ok"])

    def test_tool_arguments_cannot_change_the_rest_url(self):
        conn = FakeConn()
        tools = {t.name: t for t in build_tools(ToolEnv(graph_ctx=SimpleNamespace(conn=conn)))["tigergraph"]}
        bad = [
            ("get_vertices", {"vertex_type": "../../../query/TestGraph/setStatus?#"}),
            ("get_vertices", {"vertex_type": "Person", "where": "age>1&limit=999999"}),
            ("get_vertices", {"vertex_type": "Person", "select": "name?x=1"}),
            ("get_vertex_count", {"vertex_type": "Person/../x"}),
            ("get_edge_count", {"edge_type": "KNOWS", "source_vertex_type": "../query"}),
            ("get_edges", {"source_vertex_type": "Person", "source_vertex_id": "a",
                           "edge_type": "../../query/TestGraph/setStatus"}),
        ]
        for name, args in bad:
            out = json.loads(tools[name].invoke(args))
            self.assertFalse(out["ok"], (name, args))
        self.assertEqual(conn.calls, [])
        json.loads(tools["get_vertices"].invoke({"vertex_type": "Person", "where": "age > 30",
                                                 "select": "name,age", "sort": "-age"}))
        json.loads(tools["get_edges"].invoke({"source_vertex_type": "Person",
                                              "source_vertex_id": "../../query/x?y#", "edge_type": "KNOWS"}))
        self.assertEqual(conn.calls[0], ("getVertices", "Person", "name,age", "age > 30", "-age"))
        # The id is escaped, so it stays one path segment.
        self.assertEqual(conn.calls[1][2], "..%2F..%2Fquery%2Fx%3Fy%23")

    def test_mcp_tools_are_wrapped(self):
        seen = {}

        def fn(ctx, **kwargs):
            seen.update(kwargs)
            return {"ok": True, "summary": "sunny", "context": {"temp": 21}}

        spec = SimpleNamespace(fn=fn, description="Weather by city", args_schema_json={
            "type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]})
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()))
        tool = build_tools(env, {"weather.get_forecast": spec})["mcp"][0]
        self.assertEqual(tool.name, "weather__get_forecast")
        out = json.loads(tool.invoke({"city": "Oslo"}))
        self.assertEqual(seen, {"city": "Oslo"})
        self.assertEqual(out["context"], {"temp": 21})
        self.assertEqual(env.trace[0]["tool"], "weather__get_forecast")

    def test_registered_queries_are_their_own_group(self):
        seen = {}

        def fn(ctx, **kwargs):
            seen.update(kwargs)
            return {"ok": True, "summary": "q returned results",
                    "context": {"query_name": "plan_month", "result": [{"month": 12}]}}

        spec = SimpleNamespace(fn=fn, description="Returns the month the plan is decided.",
                               args_schema_json={"type": "object", "properties": {}})
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()))
        groups = build_tools(env, registered_queries={"graphrag__gsql__plan_month": spec})
        self.assertEqual(groups["mcp"], [])
        tool = groups["registered"][0]
        self.assertEqual(tool.name, "graphrag__gsql__plan_month")
        out = json.loads(tool.invoke({}))
        self.assertEqual(out["context"]["result"], [{"month": 12}])
        self.assertEqual(env.trace[0]["tool"], "graphrag__gsql__plan_month")
        self.assertEqual(build_tools(env)["registered"], [])

    def test_registered_query_rule_only_with_registered_queries(self):
        self.assertIn("graphrag__gsql__", prompts.main_prompt(
            "g", "2026-01-01", False, registered_queries=True))
        self.assertNotIn("Registered queries (tools named", prompts.main_prompt("g", "2026-01-01", False))
        self.assertIn("graphrag__gsql__", prompts.graph_analyst_prompt("g", False, True))
        analyst = prompts.graph_analyst_prompt("g", False)
        self.assertNotIn("graphrag__gsql__", analyst)
        self.assertIn("query_graph", analyst)
        self.assertNotIn("{", analyst)

    def test_tool_output_is_capped(self):
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()), max_output_chars=2000)
        mod = sys.modules["tools.graphrag_tools"]
        mod.hybrid_search = lambda ctx, q, **kw: {"ok": True, "summary": "big", "context": {
            "result": {"final_retrieval": {"c": "x" * 10000}}}}
        tool = {t.name: t for t in build_tools(env)["graphrag"]}["hybrid_search"]
        out = tool.invoke({"query": "q"})
        self.assertLess(len(out), 2300)
        self.assertIn("truncated", out)

    def test_tool_errors_are_returned_not_raised(self):
        conn = FakeConn()
        conn.getVertexCount = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=conn))
        tool = {t.name: t for t in build_tools(env)["tigergraph"]}["get_vertex_count"]
        out = json.loads(tool.invoke({"vertex_type": "Person"}))
        self.assertFalse(out["ok"])
        self.assertIn("boom", out["summary"])
        self.assertFalse(env.trace[0]["ok"])


class TestMemoryStore(_Base):
    def test_memory_crud_and_path_safety(self):
        p = mem.write_memory("G", "u", "notes/prefs.md", "x")
        self.assertEqual(p, "/memories/notes/prefs.md")
        self.assertEqual(mem.read_memory("G", "u", "/memories/notes/prefs.md"), "x")
        self.assertIsNone(mem.read_memory("G", "v", "notes/prefs.md"))
        with self.assertRaises(ValueError):
            mem.write_memory("G", "u", "../escape", "x")
        self.assertTrue(mem.delete_memory("G", "u", "notes/prefs.md"))
        self.assertFalse(mem.delete_memory("G", "u", "notes/prefs.md"))

    def test_thread_ids_cannot_collide_across_users(self):
        self.assertNotEqual(mem.thread_id("G", "a:b", "c"), mem.thread_id("G", "a", "b:c"))
        names = ["Jörg", "Jürg", "王伟", "李娜", "a b", "a_b", "a.b", "a~2Eb", ""]
        ids = {mem.thread_prefix("G", n) for n in names}
        self.assertEqual(len(ids), len(names))
        self.assertEqual(len({mem.memory_namespace("G", n) for n in names}), len(names))
        self.assertEqual(mem.memory_namespace("G", "plain_user-1"), ("deep_agent", "G", "plain_user-1", "memories"))

    def test_user_names_with_a_dot_can_use_memory(self):
        from langgraph.store.memory import InMemoryStore
        ns = mem.memory_namespace("G", "maria.schmidt@example.com")
        self.assertFalse(any("." in label for label in ns))
        store = InMemoryStore()
        store.put(ns, "/AGENTS.md", {"content": "x"})
        self.assertEqual(store.get(ns, "/AGENTS.md").value, {"content": "x"})
        p = mem.write_memory("G", "maria.schmidt@example.com", "prefs.md", "y")
        self.assertEqual(mem.read_memory("G", "maria.schmidt@example.com", p), "y")
        self.assertTrue(mem.thread_id("G", "u", "c").startswith(mem.thread_prefix("G", "u")))

    def _threads_of_two_users(self, checkpointer):
        from langgraph.checkpoint.base import empty_checkpoint
        # Two checkpoints per thread; users "u", "u_1" (a LIKE wildcard) and
        # "u2" share the "G:u" start.
        for tid in ["G:u:c1", "G:u2:x", "G:u_1:y", "G:u:c2", "G:u:c1", "H:u:z"]:
            cfg = {"configurable": {"thread_id": tid, "checkpoint_ns": ""}}
            cfg = checkpointer.put(cfg, empty_checkpoint(), {}, {})

    def _assert_threads_listed(self):
        got = mem.list_threads("G", "u")
        self.assertEqual([t["conversation_id"] for t in got], ["c1", "c2"])
        self.assertTrue(all(t["updated_at"] for t in got))
        self.assertEqual([t["conversation_id"] for t in mem.list_threads("G", "u", limit=1)], ["c1"])
        self.assertEqual([t["conversation_id"] for t in mem.list_threads("G", "u_1")], ["y"])

    def test_list_threads_reads_only_the_users_threads_memory(self):
        self._threads_of_two_users(mem.get_backends("G").checkpointer)
        self._assert_threads_listed()

    def test_list_threads_reads_only_the_users_threads_sqlite(self):
        import os
        import tempfile
        from deep_agent.settings import MemorySettings
        with tempfile.TemporaryDirectory() as d:
            mem.reset_backends_for_tests(None)
            b = mem.init_backends(MemorySettings(backend="sqlite", path=os.path.join(d, "m.sqlite")), "G")
            self.assertEqual(b.kind, "sqlite")
            self._threads_of_two_users(b.checkpointer)
            self._assert_threads_listed()
            mem.close_backends()

    def test_sqlite_backend_persists(self):
        import os
        import tempfile
        from deep_agent.settings import MemorySettings
        with tempfile.TemporaryDirectory() as d:
            mem.reset_backends_for_tests(None)
            path = os.path.join(d, "m.sqlite")
            b = mem.init_backends(MemorySettings(backend="sqlite", path=path), "G")
            self.assertEqual(b.kind, "sqlite")
            mem.write_memory("G", "u", "AGENTS.md", "hello")
            mem.close_backends()
            mem.init_backends(MemorySettings(backend="sqlite", path=path), "G")
            self.assertEqual(mem.read_memory("G", "u", "AGENTS.md"), "hello")
            mem.close_backends()

    def test_sqlite_file_behind_a_relative_symlink(self):
        # The image links configs -> ../../configs, the mounted volume.
        import os
        import tempfile
        from deep_agent.settings import MemorySettings
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "volume"))
            os.makedirs(os.path.join(d, "code"))
            # Like ../../configs from /code, the link climbs above the root
            # directory before it reaches the volume.
            up = "../" * (len(os.path.realpath(d).strip("/").split("/")) + 3)
            os.symlink(up + os.path.realpath(d).strip("/") + "/volume", os.path.join(d, "code", "configs"))
            path = os.path.join(d, "code", "configs", "graph_data", "G", "m.sqlite")
            mem.reset_backends_for_tests(None)
            try:
                b = mem.init_backends(MemorySettings(backend="sqlite", path=path), "G")
                self.assertEqual(b.kind, "sqlite")
                mem.write_memory("G", "u", "AGENTS.md", "hello")
                self.assertTrue(os.path.exists(os.path.join(d, "volume", "graph_data", "G", "m.sqlite")))
            finally:
                mem.close_backends()

    def test_each_graph_has_its_own_sqlite_file(self):
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            mem.reset_backends_for_tests(None)
            cwd = os.getcwd()
            os.chdir(d)
            try:
                for g in ("G1", "G2"):
                    mem.init_backends(memory_settings({}, g), g)
                mem.write_memory("G1", "u", "AGENTS.md", "one")
                mem.write_memory("G2", "u", "AGENTS.md", "two")
                self.assertEqual(mem.read_memory("G1", "u", "AGENTS.md"), "one")
                self.assertEqual(mem.read_memory("G2", "u", "AGENTS.md"), "two")
                for g in ("G1", "G2"):
                    self.assertTrue(os.path.exists(f"configs/graph_data/{g}/agent_memory.sqlite"))
            finally:
                mem.close_backends()
                os.chdir(cwd)


class TestAgentEngineSetting(unittest.TestCase):
    def test_default_engine_is_the_deep_agent(self):
        for cfg in (None, {}, {"agent_engine": None}, {"agent_engine": ""},
                    {"agent_engine": "default"}, {"agent_engine": " Default "},
                    {"agent_engine": "deepagent"}, {"agent_engine": "DeepAgent"}):
            self.assertTrue(use_deep_agent(cfg), cfg)

    def test_legacy_selects_the_previous_engine(self):
        self.assertFalse(use_deep_agent({"agent_engine": "legacy"}))
        self.assertFalse(use_deep_agent({"agent_engine": "LEGACY"}))

    def test_unknown_value_uses_the_default(self):
        self.assertTrue(use_deep_agent({"agent_engine": "deep"}))

    def test_named_engines_do_not_follow_the_default(self):
        with mock.patch.object(settings, "DEFAULT_AGENT_ENGINE", settings.AGENT_ENGINE_LEGACY):
            self.assertFalse(use_deep_agent({}))
            self.assertFalse(use_deep_agent({"agent_engine": "default"}))
            self.assertTrue(use_deep_agent({"agent_engine": "deepagent"}))


class TestMemorySettings(unittest.TestCase):
    def test_memory_is_kept_in_the_graph_config_folder(self):
        m = memory_settings({}, "G")
        self.assertEqual((m.backend, m.path), ("sqlite", "configs/graph_data/G/agent_memory.sqlite"))

    def test_config_sets_the_memory_store(self):
        m = memory_settings({"deep_agent": {"memory_backend": " Memory "}}, "G")
        self.assertEqual(m.backend, "memory")


if __name__ == "__main__":
    unittest.main()


class TestAnswerGrounding(unittest.TestCase):
    """The agent says when nothing it found directly supports the answer."""

    def test_the_main_prompt_requires_direct_support(self):
        from deep_agent.prompts import main_prompt
        p = main_prompt("G", "2026-11-16", use_cypher=False)
        self.assertIn("directly supports the core of the question", p)
        self.assertIn("General guidance (not from the knowledge graph)", p)
        self.assertIn("set answered_question to false", p)
        self.assertIn("has no record of it", p)

    def test_the_document_researcher_separates_direct_and_related_passages(self):
        from deep_agent.prompts import document_researcher_prompt
        self.assertIn("only related", document_researcher_prompt("G"))


class TestDeepAgentInstructions(unittest.TestCase):
    """The Deep Agent has its own per-graph instructions, separate from the
    React agent's prompt."""

    def test_the_agent_reads_its_own_instructions(self):
        asked = []
        llm = SimpleNamespace(get_user_portion=lambda name: asked.append(name) or f"text of {name}")
        agent = DeepGraphRAGAgent.__new__(DeepGraphRAGAgent)
        agent.llm = llm
        style, extra = agent._instructions()
        self.assertEqual(extra, "text of deep_agent.txt")
        self.assertNotIn("agentic_agent.txt", asked)

    def _model(self, prompt_dir):
        from common.llm_services.base_llm import LLM_Model
        m = LLM_Model.__new__(LLM_Model)
        m.prompt_path = prompt_dir + "/"
        m._graphname = None
        return m

    def test_empty_by_default_without_the_react_agent_strategy(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            m = self._model(d)
            self.assertEqual(m.get_user_portion("deep_agent.txt"), "")
            self.assertNotEqual(m.get_user_portion("agentic_agent.txt"), "")

    def test_saved_instructions_are_used(self):
        import os, tempfile
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "deep_agent.txt"), "w") as f:
                f.write("Search error messages verbatim first.")
            self.assertEqual(self._model(d).get_user_portion("deep_agent.txt"),
                             "Search error messages verbatim first.")


class TestSearchGuidance(unittest.TestCase):
    def test_the_prompt_leads_with_documents_and_follows_exact_references(self):
        from deep_agent.prompts import main_prompt
        p = main_prompt("G", "2026-11-16", use_cypher=False)
        self.assertIn("start with a document", p)
        self.assertIn("search for those exact words", p)


class TestThinking(unittest.TestCase):
    def test_thought_from_each_provider_form(self):
        # Gemini thinking part, then the text the model wrote.
        gem = AIMessage(content=[{"type": "thinking", "thinking": "Count by project."},
                                 {"type": "text", "text": "Counting now."}])
        self.assertEqual(message_thought(gem), "Count by project.\n\nCounting now.")
        # OpenAI Responses reasoning item with a summary list.
        oai = AIMessage(content="", additional_kwargs={"reasoning": {
            "type": "reasoning", "summary": [{"type": "summary_text", "text": "Need the 2024 rows."}]}})
        self.assertEqual(message_thought(oai), "Need the 2024 rows.")
        self.assertEqual(message_thought(AIMessage(content="")), "")

    def test_with_thinking_turns_on_summaries_only_where_it_changes_nothing_else(self):
        from pydantic import BaseModel

        class Gemini(BaseModel):
            include_thoughts: bool = None

        class OpenAI(BaseModel):
            reasoning: dict = None

        self.assertTrue(with_thinking(Gemini()).include_thoughts)
        # No reasoning effort set: the model does not reason, so nothing changes.
        self.assertIsNone(with_thinking(OpenAI()).reasoning)
        self.assertIsNone(with_thinking(OpenAI(reasoning={"effort": "none"})).reasoning.get("summary"))
        self.assertEqual(with_thinking(OpenAI(reasoning={"effort": "low"})).reasoning,
                         {"effort": "low", "summary": "auto"})

    def test_show_thinking_setting(self):
        self.assertTrue(settings.agent_settings({}).show_thinking)
        self.assertFalse(settings.agent_settings({"deep_agent": {"show_thinking": False}}).show_thinking)



class TestTraceResult(unittest.TestCase):
    """View Trace shows what each tool returned, not only its summary."""

    def _record(self, out):
        from deep_agent.tools import _run_tool
        env = ToolEnv(graph_ctx=SimpleNamespace(conn=FakeConn()))
        _run_tool(env, "get_vertex_count", "Counting", {"vertex_type": "T"}, lambda: out)
        return env

    def test_result_kept_in_trace_and_step_output(self):
        from deep_agent.agent import DeepGraphRAGAgent
        env = self._record({"ok": True, "summary": "vertex count", "result": 3128})
        self.assertEqual(env.trace[0]["result"], 3128)
        usage = SimpleNamespace(thoughts=[], calls=[], totals=lambda: {})
        step = DeepGraphRAGAgent._steps(env, usage, None)[0]
        self.assertEqual(step["output"], {"ok": True, "summary": "vertex count", "result": 3128})

    def test_zero_and_empty_results_are_kept(self):
        self.assertEqual(self._record({"ok": True, "summary": "vertex count", "result": 0}).trace[0]["result"], 0)
        self.assertEqual(self._record({"ok": False, "summary": "no rows", "result": []}).trace[0]["result"], [])

    def test_passages_and_errors_when_no_result(self):
        env = self._record({"ok": True, "summary": "1 chunk", "passages": {"c1": "text"}})
        self.assertEqual(env.trace[0]["result"], {"c1": "text"})
        env = self._record({"ok": False, "summary": "the query was rejected", "errors": ["bad PRINT"]})
        self.assertEqual(env.trace[0]["result"], ["bad PRINT"])

    def test_nothing_kept_for_the_schema(self):
        env = self._record({"ok": True, "summary": "schema", "schema": "x" * 50000})
        self.assertNotIn("result", env.trace[0])

    def test_long_result_is_cut(self):
        from deep_agent.tools import TRACE_RESULT_CHARS
        rows = [{"id": i, "text": "y" * 100} for i in range(200)]
        kept = self._record({"ok": True, "summary": "rows returned", "result": rows}).trace[0]["result"]
        self.assertIsInstance(kept, str)
        self.assertTrue(kept.startswith('[{"id": 0'))
        self.assertLess(len(kept), TRACE_RESULT_CHARS + 60)
        self.assertIn("more characters]", kept)
