"""The generate, check and run loop shared by generated GSQL and openCypher,
and the time limit of one run."""
import threading
import unittest
from unittest import mock

try:
    import requests
    from tools import query_loop as ql
except ImportError as exc:  # needs the app environment
    raise unittest.SkipTest(f"app environment unavailable: {exc}")


class FakeConn:
    """A connection whose requests send ``responseConfigHeader``, as pyTigerGraph's do."""

    def __init__(self, timeout="5000000"):
        self.responseConfigHeader = {"GSQL-TIMEOUT": timeout, "RESPONSE-LIMIT": "5000000"}
        self.sent = []

    def _req(self, method, url, authMode="token", *args, **kwargs):
        self.sent.append((dict(self.responseConfigHeader), authMode))
        return [{"n": 1}]

    def runInterpretedQuery(self, text):
        return self._req("POST", "/interpreted_query", "pwd")


class Proxy:
    """Like TigerGraphConnectionProxy: replaces the connection's _req with its own."""

    def __init__(self, raw, auth_mode="pwd"):
        self.original_req = raw._req
        raw._req = self._req
        self._tg_connection = raw
        self.auth_mode = auth_mode

    def _req(self, method, url, authMode="token", *args, **kwargs):
        mode = authMode if self.auth_mode == "pwd" else "token"
        return self.original_req(method, url, mode, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._tg_connection, name)


class TestTimeLimit(unittest.TestCase):
    def test_limit_goes_on_a_copy_and_the_shared_connection_is_unchanged(self):
        raw = FakeConn()
        conn = Proxy(raw)
        ql.run_interpreted(conn, "INTERPRET QUERY () FOR GRAPH G { PRINT 1; }", 30_000)
        self.assertEqual(raw.sent[-1][0]["GSQL-TIMEOUT"], "30000")
        self.assertEqual(raw.responseConfigHeader["GSQL-TIMEOUT"], "5000000")
        conn.runInterpretedQuery("x")
        self.assertEqual(raw.sent[-1][0]["GSQL-TIMEOUT"], "5000000")

    def test_copy_sends_its_own_limit(self):
        raw = FakeConn()
        seen = []
        orig = FakeConn._req

        def spy(self, method, url, authMode="token", *args, **kwargs):
            seen.append((self.responseConfigHeader["GSQL-TIMEOUT"], authMode))
            return orig(self, method, url, authMode, *args, **kwargs)
        with mock.patch.object(FakeConn, "_req", spy):
            conn = Proxy(raw, auth_mode="token")
            ql.run_interpreted(conn, "q", 30_000)
        self.assertEqual(seen, [("30000", "token")])  # the proxy's token rule is kept

    def test_lower_connection_limit_wins(self):
        raw = FakeConn(timeout="10000")
        with mock.patch.object(FakeConn, "runInterpretedQuery",
                               lambda self, text: [{"t": self.responseConfigHeader["GSQL-TIMEOUT"]}]):
            self.assertEqual(ql.run_interpreted(Proxy(raw), "q", 30_000), [{"t": "10000"}])

    def test_parallel_runs_keep_their_own_limits(self):
        raw = FakeConn()
        conn = Proxy(raw)
        barrier = threading.Barrier(2)
        seen = {}

        def run(self, text):
            barrier.wait(timeout=5)
            seen[text] = self.responseConfigHeader["GSQL-TIMEOUT"]
            return []
        with mock.patch.object(FakeConn, "runInterpretedQuery", run):
            threads = [threading.Thread(target=ql.run_interpreted, args=(conn, name, ms))
                       for name, ms in (("a", 30_000), ("b", 90_000))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(seen, {"a": "30000", "b": "90000"})
        self.assertEqual(raw.responseConfigHeader["GSQL-TIMEOUT"], "5000000")

    def test_without_a_header_the_connection_runs_the_query(self):
        conn = mock.Mock()
        conn.runInterpretedQuery.return_value = [{"n": 1}]
        self.assertEqual(ql.run_interpreted(conn, "q", 30_000), [{"n": 1}])

    def test_timeouts_are_recognised(self):
        from pyTigerGraph.common.exception import TigerGraphException
        self.assertTrue(ql.is_timeout(requests.exceptions.ReadTimeout("read timed out")))
        self.assertTrue(ql.is_timeout(TigerGraphException(
            "Runtime Error: exceeded the query timeout threshold", "REST-3000")))
        self.assertFalse(ql.is_timeout(TigerGraphException("Type Check Error", "GSQL-1")))
        self.assertFalse(ql.is_timeout(RuntimeError("timeout")))


def _timeout():
    exc = RuntimeError("exceeded the query timeout threshold")
    exc.code = "REST-3000"
    return exc


class TestLoop(unittest.TestCase):
    def _loop(self, queries, runs, max_runs=5, checks=None):
        gen = mock.Mock(_run=mock.Mock(side_effect=list(queries)))
        run = mock.Mock(side_effect=list(runs))
        check = mock.Mock(side_effect=checks) if checks else mock.Mock(return_value=[])
        attempts, stats = [], {}
        out = ql.generate_and_run(gen, "q", check, run, max_runs=max_runs,
                                  attempts=attempts, stats=stats)
        return out, gen, run, attempts, stats

    def test_timeout_reruns_the_same_query_with_more_time(self):
        out, gen, run, _, stats = self._loop(["A"], [_timeout(), {"n": 1}])
        self.assertEqual(out, ("A", {"n": 1}))
        self.assertEqual(gen._run.call_count, 1)
        self.assertEqual([c[0] for c in run.call_args_list],
                         [("A", ql.QUERY_TIMEOUT_MS), ("A", 3 * ql.QUERY_TIMEOUT_MS)])
        self.assertEqual(stats, {"checks": 1, "runs": 2})

    def test_second_timeout_stops(self):
        out, gen, _, attempts, _ = self._loop(["A", "B"], [_timeout(), _timeout()])
        self.assertEqual(out, (None, None))
        self.assertEqual(gen._run.call_count, 1)
        self.assertEqual(attempts[-1]["outcome"], "timed out twice; stopped")

    def test_timeout_without_runs_left_stops(self):
        out, _, run, attempts, _ = self._loop(["A"], [_timeout()], max_runs=1)
        self.assertEqual(out, (None, None))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(attempts[-1]["outcome"], "timed out; no runs left")

    def test_runs_are_limited(self):
        queries = [f"Q{i}" for i in range(20)]
        runs = [RuntimeError(f"error {i}") for i in range(20)]
        out, _, run, _, stats = self._loop(queries, runs, max_runs=3)
        self.assertEqual(out, (None, None))
        self.assertEqual(run.call_count, 3)
        self.assertEqual(stats, {"checks": 3, "runs": 3})

    def test_failed_checks_do_not_use_runs(self):
        checks = [["bad"]] * 3 + [[]]
        out, _, run, _, stats = self._loop(["A", "B", "C", "D"], [{"n": 1}], checks=checks)
        self.assertEqual(out, ("D", {"n": 1}))
        self.assertEqual(stats, {"checks": 4, "runs": 1})

    def test_empty_result_without_runs_left_is_returned(self):
        out, gen, _, attempts, _ = self._loop(["A", "B"], [{"S": []}], max_runs=1)
        self.assertEqual(out, ("A", None))
        self.assertEqual(gen._run.call_count, 1)
        self.assertEqual(attempts[-1]["outcome"], "no rows")

    def test_rows_after_an_empty_result(self):
        out, gen, _, _, _ = self._loop(["A", "B"], [{"S": []}, {"S": [1]}])
        self.assertEqual(out, ("B", {"S": [1]}))
        self.assertIn(ql.NO_ROWS_EXPECTED, gen._run.call_args[0][1][-1])

    def test_failure_after_an_empty_result_keeps_the_empty_result(self):
        out, _, _, _, _ = self._loop(["A", "B", "B"], [{"S": []}, RuntimeError("bad")])
        self.assertEqual(out, ("A", None))


if __name__ == "__main__":
    unittest.main()
