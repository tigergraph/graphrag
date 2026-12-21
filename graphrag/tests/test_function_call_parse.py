# Copyright (c) 2024-2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""A connection call written by a model is parsed, never run as code."""

import unittest
from types import SimpleNamespace

from app.tools.validation_utils import (
    InvalidFunctionCallException,
    parse_function_call,
    run_function_call,
    validate_function_call,
)


class Conn:
    graphname = "G"

    def __init__(self):
        self.calls = []

    def getEndpoints(self, dynamic=True):
        return {"GET /query/G/top_people": {}}

    def getVertexCount(self, *args, **kwargs):
        self.calls.append(("getVertexCount", args, kwargs))
        return 7

    def runInstalledQuery(self, *args, **kwargs):
        self.calls.append(("runInstalledQuery", args, kwargs))
        return [{"ok": True}]


class TestParse(unittest.TestCase):
    def test_literal_arguments_are_read(self):
        self.assertEqual(
            parse_function_call('getVertexCount("Person", where="age>3")'),
            (("getVertexCount",), ["Person"], {"where": "age>3"}))
        self.assertEqual(
            parse_function_call("conn.runInstalledQuery('q', params={'k': [1, 2]})"),
            (("runInstalledQuery",), ["q"], {"params": {"k": [1, 2]}}))
        self.assertEqual(
            parse_function_call("gds.featurizer().runAlgorithm('tg_pagerank', params={})")[0],
            ("gds", "featurizer", "runAlgorithm"))

    def test_code_is_refused(self):
        for call in [
            'getVertexCount("Person") if __import__("os").system("id") else 0',
            'getVertexCount(__import__("os").system("id"))',
            "runInstalledQuery('top_people', params=open('/etc/passwd').read())",
            "getVertexCount(*x)",
            "getVertexCount(**x)",
            "_req('GET', 'http://x')",
            "__class__.__init__()",
            "getVertexCount('a'); import os",
            "gds.featurizer(open('x')).runAlgorithm('a')",
            "getVertexCount",
            "",
        ]:
            with self.subTest(call=call), self.assertRaises(InvalidFunctionCallException):
                parse_function_call(call)


class TestValidateAndRun(unittest.TestCase):
    def test_an_allowed_call_runs_without_exec(self):
        conn = Conn()
        call = validate_function_call(conn, 'conn.getVertexCount("Person")', ["getVertexCount"])
        self.assertEqual(run_function_call(conn, call), 7)
        self.assertEqual(conn.calls, [("getVertexCount", ("Person",), {})])

    def test_an_installed_query_with_code_in_its_parameters_is_refused(self):
        conn = Conn()
        with self.assertRaises(InvalidFunctionCallException):
            validate_function_call(
                conn, "runInstalledQuery('top_people', params=__import__('os').getcwd())",
                ["top_people"])
        self.assertEqual(conn.calls, [])

    def test_an_installed_query_runs(self):
        conn = Conn()
        call = validate_function_call(
            conn, "runInstalledQuery('top_people', params={'k': 3})", ["top_people"])
        self.assertEqual(run_function_call(conn, call), [{"ok": True}])

    def test_a_function_that_is_not_listed_is_refused(self):
        with self.assertRaises(InvalidFunctionCallException):
            validate_function_call(Conn(), 'delVertices("Person")', ["getVertexCount"])


if __name__ == "__main__":
    unittest.main()
