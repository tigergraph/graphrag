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

"""The rebuild status answers only callers that TigerGraph lets read the graph."""

import base64
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402


def _basic(user, password):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


class TestRebuildStatusCaller(unittest.TestCase):
    def setUp(self):
        main._status_callers.clear()
        self.client = TestClient(main.app)
        self.conn = MagicMock()
        patcher = patch.object(main, "elevate_db_connection_to_token", return_value=self.conn)
        self.elevate = patcher.start()
        self.addCleanup(patcher.stop)

    def _get(self, headers, graph="Sales"):
        return self.client.get(f"/{graph}/graphrag/rebuild_status", headers=headers)

    def test_a_caller_who_reads_the_graph_gets_the_status(self):
        resp = self._get(_basic("anna", "pw:with:colons"))
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["status"], "idle")
        self.assertEqual(self.elevate.call_args[0][1:4], ("anna", "pw:with:colons", "Sales"))

    def test_a_refused_caller_gets_403(self):
        self.conn.getVertexTypes.side_effect = Exception("permission denied")
        self.assertEqual(self._get(_basic("anna", "wrong")).status_code, 403)

    def test_a_malformed_header_gets_401(self):
        for header in ({}, {"Authorization": "Basic"}, {"Authorization": "Basic !!"},
                       {"Authorization": "Basic " + base64.b64encode(b"no-colon").decode()}):
            with self.subTest(header=header):
                self.assertEqual(self._get(header).status_code, 401)

    def test_an_unsafe_graph_name_is_refused(self):
        self.assertEqual(self._get(_basic("anna", "pw"), graph="a..b").status_code, 404)
        self.elevate.assert_not_called()

    def test_a_verified_caller_is_remembered(self):
        self._get(_basic("anna", "pw"))
        self._get(_basic("anna", "pw"))
        self.assertEqual(self.conn.getVertexTypes.call_count, 1)
        self._get(_basic("anna", "pw"), graph="HR")
        self.assertEqual(self.conn.getVertexTypes.call_count, 2)


if __name__ == "__main__":
    unittest.main()
