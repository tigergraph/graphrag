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
    def test_rows_are_capped_with_total(self):
        many = [{"S": [{"v_id": str(i)} for i in range(50)]}, {"n": 50}]
        conn = _conn(runs=[many])
        result = gg.run_gsql(conn, GOOD)
        self.assertEqual(len(result["S"]), gg.GSQL_MAX_ROWS)
        self.assertEqual(result["S_total_rows"], 50)
        self.assertEqual(result["n"], 50)

    def test_time_limit_is_set_for_the_run_and_restored(self):
        conn = _conn()
        seen = {}

        def run(code):
            seen.update(conn.responseConfigHeader)
            return ROWS
        conn.runInterpretedQuery.side_effect = run
        gg.run_gsql(conn, GOOD)
        self.assertEqual(seen["GSQL-TIMEOUT"], str(gg.GSQL_TIMEOUT_MS))
        self.assertEqual(conn.responseConfigHeader["GSQL-TIMEOUT"], "5000000")

    def test_header_restored_when_run_fails(self):
        conn = _conn(runs=[RuntimeError("boom")])
        with self.assertRaises(RuntimeError):
            gg.run_gsql(conn, GOOD)
        self.assertEqual(conn.responseConfigHeader["GSQL-TIMEOUT"], "5000000")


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

    def test_stops_on_a_repeated_query(self):
        conn = _conn(check=lambda code: {"errors": [{"msg": "bad", "line": 2}]})
        attempts = []
        body, result = gg.generate_and_run_gsql(_gen(GOOD, GOOD, OTHER), conn, "q", 5, attempts)
        self.assertEqual((body, result), (None, None))
        self.assertIn("repeated", attempts[-1]["outcome"])

    def test_stops_on_the_same_run_error(self):
        conn = _conn(runs=[RuntimeError("timeout")] * 5)
        attempts = []
        gen = _gen(GOOD, OTHER, THIRD, "PRINT 4;", "PRINT 5;")
        body, result = gg.generate_and_run_gsql(gen, conn, "q", 5, attempts)
        self.assertEqual((body, result), (None, None))
        self.assertEqual(gen._run.call_count, gg.SAME_RUN_ERROR_LIMIT)
        self.assertIn("same run error", attempts[-1]["outcome"])

    def test_no_rows(self):
        conn = _conn(runs=[[{"S": []}]])
        attempts = []
        body, result = gg.generate_and_run_gsql(_gen(GOOD), conn, "q", 5, attempts)
        self.assertEqual((body, result), (GOOD, None))
        self.assertEqual(attempts[-1]["outcome"], "no rows")

    def test_generator_error_is_retried(self):
        gen = mock.Mock(_run=mock.Mock(side_effect=[ValueError("no query"), GOOD]))
        body, _ = gg.generate_and_run_gsql(gen, _conn(), "q", 5, [])
        self.assertEqual(body, GOOD)

    def test_gives_up_after_max_attempts(self):
        conn = _conn(check=lambda code: {"errors": [{"msg": "bad", "line": 2}]})
        gen = _gen(GOOD, OTHER, THIRD)
        self.assertEqual(gg.generate_and_run_gsql(gen, conn, "q", 2, []), (None, None))
        self.assertEqual(gen._run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
