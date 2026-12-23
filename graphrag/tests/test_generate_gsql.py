"""Generated GSQL is checked before it runs, retried on errors, and capped
when it runs."""
import unittest
from unittest import mock

try:
    from tools import generate_gsql as gg
    from tools.gsql_text import wrap_created, wrap_interpreted
except ImportError as exc:  # needs the app environment
    raise unittest.SkipTest(f"app environment unavailable: {exc}")

GOOD = "S = SELECT s FROM Person:s;\nPRINT S;"
OTHER = "S = SELECT s FROM Person:s LIMIT 5;\nPRINT S;"
THIRD = "S = SELECT s FROM Person:s LIMIT 6;\nPRINT S;"
WRITE = "DELETE s FROM Person:s;"
ROWS = [{"S": [{"v_id": "a"}, {"v_id": "b"}]}]


def _conn(check=None, runs=None):
    conn = mock.Mock(graphname="G")
    conn.checkQuerySemantic.side_effect = check or (lambda code: {"warnings": [], "errors": []})
    conn.runInterpretedQuery.side_effect = runs or [ROWS]
    conn.responseConfigHeader = {"GSQL-TIMEOUT": "5000000", "RESPONSE-LIMIT": "5000000"}
    del conn._tg_connection
    return conn


def _gen(*bodies):
    return mock.Mock(_run=mock.Mock(side_effect=list(bodies)))


class TestText(unittest.TestCase):
    def test_interpreted_and_created(self):
        self.assertEqual(wrap_interpreted("G", " PRINT 1; "),
                         "INTERPRET QUERY () FOR GRAPH G {\nPRINT 1;\n}")
        self.assertEqual(wrap_created("G", "top_people", "PRINT 1;"),
                         "CREATE QUERY top_people() FOR GRAPH G {\nPRINT 1;\n}")

    def test_names_must_be_identifiers(self):
        for bad in ("", "1x", "a b", "G}{ DROP", "x;"):
            with self.subTest(bad):
                with self.assertRaises(ValueError):
                    wrap_interpreted(bad, "PRINT 1;")
                with self.assertRaises(ValueError):
                    wrap_created("G", bad, "PRINT 1;")


class TestCheck(unittest.TestCase):
    def test_write_is_refused_before_tigergraph_sees_it(self):
        conn = _conn()
        errors = gg.check_gsql(conn, WRITE)
        self.assertTrue(errors)
        self.assertIn("Refused", errors[0])
        conn.checkQuerySemantic.assert_not_called()

    def test_errors_report_body_lines(self):
        conn = _conn(check=lambda code: {"errors": [
            {"msg": "no type can be inferred for s.x", "line": 3, "charpositioninline": 8}]})
        self.assertEqual(gg.check_gsql(conn, GOOD),
                         ["line 2, column 8: no type can be inferred for s.x"])
        sent = conn.checkQuerySemantic.call_args[0][0]
        self.assertTrue(sent.startswith("INTERPRET QUERY () FOR GRAPH G {\n"))

    def test_valid_query(self):
        self.assertEqual(gg.check_gsql(_conn(), GOOD), [])

    def test_check_unavailable(self):
        def unavailable(code):
            raise RuntimeError("only supported on versions of TigerGraph >= 4.0")
        self.assertIsNone(gg.check_gsql(_conn(check=unavailable), GOOD))


class TestRun(unittest.TestCase):
    def test_rows_are_not_cut(self):
        many = [{"S": [{"v_id": str(i)} for i in range(50)]}, {"n": 50}]
        result = gg.run_gsql(_conn(runs=[many]), GOOD)
        self.assertEqual(len(result["S"]), 50)
        self.assertEqual(result["n"], 50)

    def test_repeated_print_keys_keep_every_value(self):
        blocks = [{"total": 1}, {"total": 2}, {"total": 3, "n": 9}]
        result = gg.run_gsql(_conn(runs=[blocks]), GOOD)
        self.assertEqual(result, {"total": 1, "total#2": 2, "total#3": 3, "n": 9})

    def test_run_has_a_time_limit(self):
        conn = _conn()
        with mock.patch.object(gg, "run_interpreted", return_value=ROWS) as run:
            gg.run_gsql(conn, GOOD)
        self.assertEqual(run.call_args[0][2], gg.QUERY_TIMEOUT_MS)


class TestGenerateAndRun(unittest.TestCase):
    def test_first_query_runs(self):
        attempts = []
        body, result = gg.generate_and_run_gsql(_gen(GOOD), _conn(), "q", 5, attempts)
        self.assertEqual(body, GOOD)
        self.assertEqual(result, ROWS[0])
        self.assertEqual(attempts, [])

    def test_refused_write_is_retried_and_never_run(self):
        conn = _conn()
        gen = _gen(WRITE, GOOD)
        attempts = []
        body, _ = gg.generate_and_run_gsql(gen, conn, "q", 5, attempts)
        self.assertEqual(body, GOOD)
        self.assertEqual(attempts[0]["outcome"], "failed check")
        self.assertEqual(conn.runInterpretedQuery.call_count, 1)
        history = gen._run.call_args_list[1][0][1]
        self.assertIn("Refused", history[0])

    def test_check_error_is_retried(self):
        calls = iter([{"errors": [{"msg": "bad", "line": 2, "charpositioninline": 0}]},
                      {"errors": []}])
        conn = _conn(check=lambda code: next(calls))
        attempts = []
        body, _ = gg.generate_and_run_gsql(_gen(OTHER, GOOD), conn, "q", 5, attempts)
        self.assertEqual(body, GOOD)
        self.assertIn("line 1, column 0: bad", attempts[0]["error"])
        self.assertEqual(conn.runInterpretedQuery.call_count, 1)

    def test_run_error_is_retried_with_body_lines(self):
        conn = _conn(runs=[RuntimeError("Type Check Error (TYP-8017): line 3, col 9"), ROWS])
        attempts = []
        body, result = gg.generate_and_run_gsql(_gen(OTHER, GOOD), conn, "q", 5, attempts)
        self.assertEqual(body, GOOD)
        self.assertIn("line 2, col 9", attempts[0]["error"])

    def test_no_rows_expected_keeps_the_empty_result(self):
        conn = _conn(runs=[[{"S": []}]])
        attempts, stats = [], {}
        body, result = gg.generate_and_run_gsql(_gen(GOOD, gg.NO_ROWS_EXPECTED), conn, "q", 5,
                                                attempts, stats)
        self.assertEqual((body, result), (GOOD, None))
        self.assertEqual(stats, {"checks": 2, "runs": 1})

    def test_stops_on_a_repeated_query(self):
        conn = _conn(check=lambda code: {"errors": [{"msg": "bad", "line": 2}]})
        attempts = []
        body, result = gg.generate_and_run_gsql(_gen(GOOD, GOOD, OTHER), conn, "q", 5, attempts)
        self.assertEqual((body, result), (None, None))
        self.assertIn("repeated", attempts[-1]["outcome"])

    def test_stops_on_the_same_run_error(self):
        conn = _conn(runs=[RuntimeError("bad plan")] * 5)
        attempts = []
        gen = _gen(GOOD, OTHER, THIRD, "PRINT 4;", "PRINT 5;")
        body, result = gg.generate_and_run_gsql(gen, conn, "q", 5, attempts)
        self.assertEqual((body, result), (None, None))
        self.assertEqual(gen._run.call_count, 2)
        self.assertIn("same run error", attempts[-1]["outcome"])

    def test_no_rows_twice_is_no_data(self):
        conn = _conn(runs=[[{"S": []}], [{"S": []}]])
        attempts = []
        gen = _gen(GOOD, OTHER)
        body, result = gg.generate_and_run_gsql(gen, conn, "q", 5, attempts)
        self.assertEqual((body, result), (OTHER, None))
        self.assertIn("Returned no rows", gen._run.call_args[0][1][-1])
        self.assertEqual(attempts[-1]["outcome"], "no rows")

    def test_generator_error_is_retried(self):
        gen = mock.Mock(_run=mock.Mock(side_effect=[ValueError("no query"), GOOD]))
        body, _ = gg.generate_and_run_gsql(gen, _conn(), "q", 5, [])
        self.assertEqual(body, GOOD)

    def test_gives_up_after_the_check_budget(self):
        conn = _conn(check=lambda code: {"errors": [{"msg": "bad", "line": 2}]})
        gen = _gen(*[f"PRINT {i};" for i in range(10)])
        self.assertEqual(gg.generate_and_run_gsql(gen, conn, "q", 2, []), (None, None))
        self.assertEqual(gen._run.call_count, 4)
        conn.runInterpretedQuery.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class TestQueryBody(unittest.TestCase):
    def test_reply_forms(self):
        cases = {
            "plain": GOOD,
            "fenced": f"```gsql\n{GOOD}\n```",
            "use graph": f"USE GRAPH G\n{GOOD}",
            "interpret header": f"INTERPRET QUERY () FOR GRAPH G {{\n{GOOD}\n}}",
            "create header": f"```\nCREATE OR REPLACE QUERY q(STRING x) FOR GRAPH G {{\n{GOOD}\n}}\n```",
            "windows lines": GOOD.replace("\n", "\r\n"),
        }
        for name, reply in cases.items():
            with self.subTest(name):
                self.assertEqual(gg.query_body(reply), GOOD)

    def test_anything_else_is_left_for_the_write_check(self):
        reply = f"{GOOD}\n}}\nCREATE QUERY evil() FOR GRAPH G {{ PRINT 1;"
        self.assertTrue(gg.write_check(gg.query_body(reply)))


class TestGenerator(unittest.TestCase):
    def _tool(self, reply):
        from common.llm_services.base_llm import LLM_Model
        llm = mock.Mock(query_guidance_block="")
        fake = mock.Mock(prompt_path="", _read_prompt_file=mock.Mock(return_value=None))
        llm.generate_gsql_prompt = LLM_Model.generate_gsql_prompt.fget(fake)
        llm.invoke_with_parser.return_value = reply
        tool = gg.GenerateGSQL(mock.Mock(graphname="G"), llm)
        return tool, llm

    def test_no_rows_expected_reply_is_passed_on(self):
        snap = mock.Mock(schema_rep="", schema_version=1)
        with mock.patch.object(gg, "render_schema_rep", return_value=snap):
            tool, _ = self._tool("NO_ROWS_EXPECTED")
            self.assertEqual(tool._run("who?", []), gg.NO_ROWS_EXPECTED)

    def test_returns_only_the_body(self):
        snap = mock.Mock(schema_rep="Person(name STRING)", schema_version=1)
        with mock.patch.object(gg, "render_schema_rep", return_value=snap):
            tool, llm = self._tool(f"```gsql\nUSE GRAPH G\n{GOOD}\n```")
            self.assertEqual(tool._run("who?", []), GOOD)
        prompt, _, values = llm.invoke_with_parser.call_args[0][:3]
        text = prompt.invoke(values).to_string()
        self.assertIn("who?", text)
        self.assertIn("Person(name STRING)", text)
        self.assertIn("inside the query's braces", text)

    def test_prompt_has_the_tips_from_the_eval(self):
        from common.llm_services.base_llm import LLM_Model
        fake = mock.Mock(prompt_path="", _read_prompt_file=mock.Mock(return_value=None))
        text = LLM_Model.generate_gsql_prompt.fget(fake)
        self.assertIn('lower(a.status) == "done"', text)
        self.assertIn("Keep every filter the question names", text)
        self.assertIn("-(E1>:e1)- B:b -(E2>:e2)- C:c", text)
        strict = text.split("## Strict Requirements")[1].split("## Construction Rules")[0]
        self.assertIn("NO_ROWS_EXPECTED", strict)
        walk = text[text.index("SetAccum<STRING> @@rows;"):].split("`", 1)[0]
        self.assertEqual(gg.write_check(walk), [])

    def test_reply_without_a_query_is_an_error(self):
        snap = mock.Mock(schema_rep="", schema_version=1)
        with mock.patch.object(gg, "render_schema_rep", return_value=snap):
            tool, _ = self._tool("I cannot answer that.")
            with self.assertRaises(ValueError):
                tool._run("who?", [])
