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

"""A rebuild removes replaced document versions only when asked."""

import asyncio
import base64
import os
import sys
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from graphrag import replaced_versions as rv  # noqa: E402

AUTH = {"Authorization": "Basic " + base64.b64encode(b"anna:pw").decode()}


def _schema(versions=True, images=True):
    doc_attrs = [{"AttributeName": "epoch_added"}]
    edges = [{"Name": "HAS_CHILD"}]
    vertices = [{"Name": "Document", "Attributes": doc_attrs}]
    if versions:
        doc_attrs.append({"AttributeName": "outdated"})
        edges.append({"Name": "SUPERSEDED_BY"})
    if images:
        vertices.append({"Name": "Image", "Attributes": []})
        edges.append({"Name": "HAS_IMAGE"})
    return {"VertexTypes": vertices, "EdgeTypes": edges}


class TestRemovalQuery(unittest.TestCase):
    def test_the_image_step_is_there_only_for_graphs_with_images(self):
        with_images, without = rv.removal_query(True), rv.removal_query(False)
        self.assertIn("HAS_IMAGE", with_images)
        self.assertNotIn("HAS_IMAGE", without)
        for q in (with_images, without):
            self.assertNotIn("%(", q)
            # Chunks, their text and the entities only they mention go; the
            # Documents are never deleted.
            self.assertIn("DELETE(c)", q)
            self.assertIn("DELETE(t)", q)
            self.assertNotIn("DELETE(d)", q)

    def test_a_graph_without_document_versions_is_not_touched(self):
        conn = MagicMock()
        conn.getSchema = AsyncMock(return_value=_schema(versions=False))
        conn.runInterpretedQuery = AsyncMock()
        removed = asyncio.run(rv.remove_replaced_versions(conn))
        self.assertEqual(removed, {"documents": 0, "chunks": 0, "entities": 0, "images": 0})
        conn.runInterpretedQuery.assert_not_called()

    def test_counts_come_back(self):
        conn = MagicMock()
        conn.getSchema = AsyncMock(return_value=_schema(images=False))
        conn.runInterpretedQuery = AsyncMock(
            return_value=[{"documents": 1, "chunks": 3, "entities": 2, "images": 0}])
        removed = asyncio.run(rv.remove_replaced_versions(conn))
        self.assertEqual(removed, {"documents": 1, "chunks": 3, "entities": 2, "images": 0})
        self.assertNotIn("HAS_IMAGE", conn.runInterpretedQuery.call_args[0][0])


class TestRebuildOption(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.conn = MagicMock()
        self.conn.customizeHeader = AsyncMock()
        for target, value in (
            ("elevate_db_connection_to_token", self.conn),
            ("reload_db_config", {"status": "success", "message": ""}),
        ):
            p = patch.object(main, target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        main.running_tasks.clear()
        self.addCleanup(main.running_tasks.clear)

    def _start(self, query=""):
        with patch.object(main, "run_with_tracking", new=AsyncMock()) as run:
            resp = self.client.get(f"/Sales/graphrag/consistency_update{query}", headers=AUTH)
        self.assertEqual(resp.status_code, 200, resp.text)
        return run.call_args[0][-1]

    def test_removal_is_off_unless_asked(self):
        self.assertEqual(self._start(), {"remove_replaced": False})
        self.assertEqual(self._start("?remove_replaced=true"), {"remove_replaced": True})


class TestRunWithTracking(unittest.TestCase):
    def setUp(self):
        self.addCleanup(main.running_tasks.clear)

    @contextmanager
    def _env(self):
        usage = MagicMock()
        usage.summary.return_value = {}
        track = MagicMock()
        track.return_value.__enter__.return_value = usage
        ok = {"status": "success", "message": ""}
        with patch.object(main.run_usage, "track_run", track), \
             patch.object(main, "get_completion_config", return_value={}), \
             patch("common.config.reload_llm_config", return_value=ok), \
             patch("common.config.reload_db_config", return_value=ok), \
             patch("common.config.reload_graphrag_config", return_value=ok):
            yield

    def _run(self, fn):
        conn = MagicMock()
        conn.getVertexTypes = AsyncMock(return_value=[])

        async def go():
            await main.run_with_tracking("Sales:graphrag", fn, "Sales", conn,
                                         {"remove_replaced": True})
        with self._env():
            asyncio.run(go())
        return main.running_tasks["Sales:graphrag"]

    def test_options_reach_a_run_that_takes_them(self):
        seen = {}

        async def run(graphname, conn, progress=None, remove_replaced=False):
            seen["remove_replaced"] = remove_replaced
            return {"warnings": [], "removed_versions": {"chunks": 2, "entities": 1}}
        status = self._run(run)
        self.assertTrue(seen["remove_replaced"])
        self.assertEqual(status["removed_versions"], {"chunks": 2, "entities": 1})

    def test_a_run_without_options_still_runs_once(self):
        calls = []

        async def legacy(graphname, conn):
            calls.append(graphname)
        self.assertEqual(self._run(legacy)["status"], "completed")
        self.assertEqual(calls, ["Sales"])


if __name__ == "__main__":
    unittest.main()
