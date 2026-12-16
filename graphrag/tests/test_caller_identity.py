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

"""Who the caller is: the SHOW USER parser, the name stored with chat history,
and the header sent to chat-history. Also the time limit of query tools."""

import base64
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.security import HTTPBasicCredentials

from app.main import app  # noqa: F401  (registers routers.ui)

sys.modules.setdefault("app.routers.ui", sys.modules["routers.ui"])

from app.routers import ui  # noqa: E402

# SHOW USER as TigerGraph 4.3 prints it for a user with a graph role only.
ORDINARY = """\
  - Name: anna
    - Graph 'Sales' Roles: admin
    - Disabled: false
"""

# SHOW USER for a superuser: every user, "*" before the caller.
SUPERUSER = """\
  - Name: tigergraph
    - Global Roles: superuser
  * - Name: bob
    - Global Roles: superuser, globaldesigner
    - Graph 'Sales' Roles: admin
  - Name: anna
    - Graph 'Sales' Roles: admin
"""


class TestShowUserParser(unittest.TestCase):
    def test_ordinary_user_gets_their_own_block(self):
        self.assertEqual(ui._parse_user_roles_detail(ORDINARY),
                         ([], {"Sales": ["admin"]}, "anna"))

    def test_superuser_gets_the_marked_block(self):
        global_roles, graph_roles, name = ui._parse_user_roles_detail(SUPERUSER)
        self.assertEqual(name, "bob")
        self.assertEqual(global_roles, ["superuser", "globaldesigner"])
        self.assertEqual(graph_roles, {"Sales": ["admin"]})

    def test_several_unmarked_blocks_are_unknown(self):
        out = "  - Name: anna\n  - Name: bob\n"
        self.assertEqual(ui._parse_user_roles_detail(out), ([], {}, ""))

    def test_a_graph_admin_who_is_not_a_superuser_is_a_document_admin(self):
        global_roles, graph_roles, _ = ui._parse_user_roles_detail(ORDINARY)
        self.assertTrue(ui._is_document_admin(global_roles, graph_roles, "Sales"))
        self.assertFalse(ui._is_document_admin(global_roles, graph_roles, "Other"))


class TestCallerName(unittest.TestCase):
    def test_name_comes_from_tigergraph(self):
        with patch.object(ui, "_get_user_role_details", return_value=([], {}, "Jörg")):
            self.assertEqual(ui._caller_name("__GSQL__secret", "s"), "Jörg")

    def test_a_password_sign_in_keeps_its_name_when_tigergraph_names_nobody(self):
        with patch.object(ui, "_get_user_role_details", side_effect=RuntimeError("down")):
            self.assertEqual(ui._caller_name("anna", "pw"), "anna")

    def test_a_shared_sign_in_name_is_never_used_as_the_caller(self):
        for shared in ("__GSQL__secret", ui._UI_TOKEN_SENTINEL):
            with patch.object(ui, "_get_user_role_details", side_effect=RuntimeError("down")):
                self.assertEqual(ui._caller_name(shared, "x"), "")
            with patch.object(ui, "_get_user_role_details", return_value=([], {}, "")):
                self.assertEqual(ui._caller_name(shared, "x"), "")


class TestSignInWithGraphRolesOnly(unittest.TestCase):
    """TigerGraph refuses to list graphs to a user with roles on single graphs
    only; the user still signs in, with the graphs of their roles."""

    def _conn(self, error):
        class Conn:
            def __init__(self, **kw):
                pass

            def listGraphs(self):
                raise ui.TigerGraphException(error, None)

        return Conn

    def test_the_graphs_of_the_users_roles_are_used(self):
        denied = ("User 'anna' does not have the permission to run the command. "
                  "Required privilege on global: READ_SCHEMA.")
        with patch.object(ui, "TigerGraphConnection", self._conn(denied)), \
                patch.object(ui, "_get_user_role_details",
                             return_value=([], {"Sales": ["admin"], "HR": ["queryreader"]}, "anna")):
            graphs, _ = ui.auth("anna", "pw")
        self.assertEqual(graphs, ["HR", "Sales"])

    def test_a_user_without_any_graph_role_is_refused(self):
        denied = "Required privilege on global: READ_SCHEMA."
        with patch.object(ui, "TigerGraphConnection", self._conn(denied)), \
                patch.object(ui, "_get_user_role_details", return_value=([], {}, "anna")):
            with self.assertRaises(ui.HTTPException) as ctx:
                ui.auth("anna", "pw")
        self.assertEqual(ctx.exception.status_code, 403)

    def test_a_wrong_password_is_still_401(self):
        with patch.object(ui, "TigerGraphConnection", self._conn("Authentication failed.")):
            with self.assertRaises(ui.HTTPException) as ctx:
                ui.auth("anna", "wrong")
        self.assertEqual(ctx.exception.status_code, 401)


class TestChatHistoryHeader(unittest.TestCase):
    def test_token_sign_in_is_sent_as_bearer(self):
        creds = HTTPBasicCredentials(username=ui._UI_TOKEN_SENTINEL, password="tok")
        self.assertEqual(ui._chat_history_auth_header(creds), "Bearer tok")

    def test_password_and_secret_are_sent_with_their_password(self):
        for user, pw in (("anna", "pw"), ("__GSQL__secret", "s3cret")):
            creds = HTTPBasicCredentials(username=user, password=pw)
            expected = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
            self.assertEqual(ui._chat_history_auth_header(creds), expected)


class TestQueryToolTimeLimit(unittest.TestCase):
    def _conn(self, header):
        class Raw:
            def __init__(self):
                self.responseConfigHeader = header
                self.sent = []

            def _req(self, method, url, authMode="pwd", *a, **kw):
                self.sent.append(dict(self.responseConfigHeader))

        return Raw()

    def test_a_connection_without_a_limit_gets_the_configured_one(self):
        from tools import gsql_query_tools as qt
        conn = self._conn({})
        with patch.dict("common.config.db_config", {"default_timeout": 120}):
            runner = qt._with_limit(conn)
        self.assertIsNot(runner, conn)
        self.assertEqual(runner.responseConfigHeader["GSQL-TIMEOUT"], "120000")
        self.assertEqual(conn.responseConfigHeader, {})

    def test_a_lower_limit_on_the_connection_is_kept(self):
        from tools import gsql_query_tools as qt
        conn = self._conn({"GSQL-TIMEOUT": "5000"})
        with patch.dict("common.config.db_config", {"default_timeout": 300}):
            runner = qt._with_limit(conn)
        self.assertEqual(runner.responseConfigHeader["GSQL-TIMEOUT"], "5000")

    def test_a_connection_without_headers_is_used_as_is(self):
        from tools import gsql_query_tools as qt
        conn = SimpleNamespace()
        self.assertIs(qt._with_limit(conn), conn)


if __name__ == "__main__":
    unittest.main()
