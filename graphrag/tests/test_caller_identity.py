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

    def test_a_busy_catalog_is_503(self):
        busy = "Try lock timeout, failed to lock catalog. Another command is running."
        with patch.object(ui, "TigerGraphConnection", self._conn(busy)), \
                patch.object(ui, "_get_user_role_details") as roles:
            with self.assertRaises(ui.HTTPException) as ctx:
                ui.auth("anna", "pw")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertIn("Retry-After", ctx.exception.headers)
        roles.assert_not_called()


class TestChatHistoryHeader(unittest.TestCase):
    def test_token_sign_in_is_sent_as_bearer(self):
        creds = HTTPBasicCredentials(username=ui._UI_TOKEN_SENTINEL, password="tok")
        self.assertEqual(ui._chat_history_auth_header(creds), "Bearer tok")

    def test_password_and_secret_are_sent_with_their_password(self):
        for user, pw in (("anna", "pw"), ("__GSQL__secret", "s3cret")):
            creds = HTTPBasicCredentials(username=user, password=pw)
            expected = "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()
            self.assertEqual(ui._chat_history_auth_header(creds), expected)


class TestChatHistoryPath(unittest.TestCase):
    def test_an_id_is_one_path_segment(self):
        self.assertEqual(ui._path_part("conv.1"), "conv.1")
        self.assertEqual(ui._path_part("x?merge=true"), "x%3Fmerge%3Dtrue")
        self.assertEqual(ui._path_part("../messages"), "..%2Fmessages")

    def test_the_conversation_id_cannot_add_a_query(self):
        sent = []

        class Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url, headers=None):
                sent.append(url)
                return SimpleNamespace(raise_for_status=lambda: None, json=lambda: [])

        creds = HTTPBasicCredentials(username="anna", password="pw")
        with patch.object(ui.httpx, "AsyncClient", Client), \
                patch.dict(ui.graphrag_config, {"chat_history_api": "http://ch:8002"}):
            import asyncio
            asyncio.run(ui.load_conversation_history("x?merge=true", creds))
        self.assertEqual(sent, ["http://ch:8002/conversation/x%3Fmerge%3Dtrue"])


class TestServerFolderIngest(unittest.TestCase):
    """The ingest API reads any server folder only for a superuser. A graph
    admin ingests the graph's own stored files."""

    def _request(self):
        header = "Basic " + base64.b64encode(b"anna:pw").decode()
        return SimpleNamespace(headers={"authorization": header},
                               state=SimpleNamespace(conn=object()))

    def _create(self, global_roles, data_path):
        import routers.supportai as rest
        from common.py_schemas.schemas import CreateIngestConfig
        cfg = CreateIngestConfig(data_source="server",
                                 data_source_config={"data_path": data_path})
        with patch.object(ui, "_require_document_admin"), \
                patch.object(ui, "_get_user_role_details",
                             return_value=(global_roles, {"Sales": ["admin"]}, "anna")), \
                patch.object(rest.supportai, "create_ingest", return_value="created"):
            return rest.create_ingest("Sales", cfg, self._request(), None)

    def _ingest(self, global_roles, data_path):
        import routers.supportai as rest
        from common.py_schemas.schemas import LoadingInfo
        info = LoadingInfo(load_job_id="j", file_path=data_path,
                           data_source_id={"data_source": "server", "data_path": data_path})
        with patch.object(ui, "_require_document_admin"), \
                patch.object(ui, "_get_user_role_details",
                             return_value=(global_roles, {"Sales": ["admin"]}, "anna")), \
                patch.object(rest.supportai, "ingest", return_value="ingested"):
            return rest.ingest("Sales", info, self._request(), None)

    def test_a_graph_admin_cannot_ingest_another_server_folder(self):
        for call in (self._create, self._ingest):
            with self.subTest(call=call.__name__), self.assertRaises(ui.HTTPException) as ctx:
                call([], "configs")
            self.assertEqual(ctx.exception.status_code, 400)

    def test_a_superuser_can_ingest_a_folder_under_graph_docs(self):
        folder = "configs/graph_docs/server/Sales"
        self.assertEqual(self._create(["superuser"], folder), "created")
        self.assertEqual(self._ingest(["superuser"], folder), "ingested")

    def test_a_superuser_cannot_ingest_a_folder_outside_graph_docs(self):
        for folder in ("/data/docs", "configs", "configs/graph_docs",
                       "configs/graph_docs/../graph_configs"):
            for call in (self._create, self._ingest):
                with self.subTest(folder=folder, call=call.__name__), \
                        self.assertRaises(ui.HTTPException) as ctx:
                    call(["superuser"], folder)
                self.assertEqual(ctx.exception.status_code, 400)

    def test_the_ingest_code_refuses_a_folder_outside_graph_docs(self):
        from common.utils import graph_docs
        from common.py_schemas.schemas import CreateIngestConfig
        import supportai.supportai as core
        self.assertTrue(graph_docs.in_docs_root("configs/graph_docs/server/Sales"))
        self.assertFalse(graph_docs.in_docs_root(""))
        cfg = CreateIngestConfig(data_source="server", file_format="multi",
                                 data_source_config={"data_path": "/etc"})
        with self.assertRaises(ValueError):
            core.create_ingest("Sales", cfg, object())


class TestGraphAdminChatService(unittest.TestCase):
    """A graph admin picks the chat model; the server's saved API keys go
    only to the hosts they were saved for."""

    CURRENT = {"llm_service": "openai", "llm_model": "gpt-4o",
               "prompt_path": "./common/prompts/openai_gpt4/",
               "authentication_configuration": {"OPENAI_API_KEY": "sk-real"}}

    def _check(self, chat_service, top_auth=None):
        data = {"graphname": "Sales", "chat_service": chat_service}
        if top_auth is not None:
            data["authentication_configuration"] = top_auth
        with patch.object(ui, "get_chat_config", return_value=dict(self.CURRENT)):
            ui._check_graph_admin_chat_service(data, "Sales")

    def _refused(self, chat_service, top_auth=None):
        with self.assertRaises(ui.HTTPException) as ctx:
            self._check(chat_service, top_auth)
        self.assertEqual(ctx.exception.status_code, 403)

    def test_another_model_with_the_saved_key_is_allowed(self):
        self._check({"llm_service": "openai", "llm_model": "gpt-4.1",
                     "authentication_configuration": {"OPENAI_API_KEY": ui.MASKED_SECRET}})

    def test_an_ollama_host_is_allowed(self):
        self._check({"llm_service": "ollama", "llm_model": "llama3",
                     "base_url": "http://ollama:11434"})

    def test_another_host_for_a_keyed_provider_is_refused(self):
        self._refused({"llm_service": "openai", "llm_model": "gpt-4o",
                       "base_url": "https://example.test/v1"})
        self._refused({"llm_service": "huggingface", "llm_model": "m",
                       "endpoint_url": "https://example.test"})

    def test_another_host_with_an_own_key_is_allowed(self):
        self._check({"llm_service": "openai", "llm_model": "gpt-4o",
                     "base_url": "https://models.example.test/v1",
                     "authentication_configuration": {"OPENAI_API_KEY": "sk-own"}})
        self._check({"llm_service": "openai", "llm_model": "gpt-4o",
                     "base_url": "https://models.example.test/v1"},
                    top_auth={"OPENAI_API_KEY": "sk-own"})

    def test_another_host_with_the_saved_key_is_refused(self):
        self._refused({"llm_service": "openai", "llm_model": "gpt-4o",
                       "base_url": "https://models.example.test/v1",
                       "authentication_configuration": {"OPENAI_API_KEY": ui.MASKED_SECRET}})
        self._refused({"llm_service": "openai", "llm_model": "gpt-4o",
                       "base_url": "https://models.example.test/v1",
                       "authentication_configuration": {"OPENAI_API_KEY": ""}})

    def test_the_prompt_folder_is_refused(self):
        self._refused({"llm_model": "gpt-4o", "prompt_path": "/code/configs/"})

    def test_the_saved_key_with_another_auth_setting_is_refused(self):
        self._refused({"llm_service": "azure", "llm_model": "gpt-4o",
                       "authentication_configuration": {
                           "OPENAI_API_KEY": ui.MASKED_SECRET,
                           "AZURE_OPENAI_ENDPOINT": "https://example.test"}})
        self._refused({"llm_model": "gpt-4o"},
                      top_auth={"OPENAI_API_KEY": ui.MASKED_SECRET,
                                "OPENAI_BASE_URL": "https://example.test"})

    def test_a_new_key_of_the_admins_own_is_allowed(self):
        self._check({"llm_service": "azure", "llm_model": "gpt-4o",
                     "authentication_configuration": {
                         "AZURE_OPENAI_API_KEY": "admin-key",
                         "AZURE_OPENAI_ENDPOINT": "https://example.test"}})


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



class TestServiceAddresses(unittest.TestCase):
    """Only a superuser changes the hosts GraphRAG calls with users' passwords."""

    CURRENT = {"ecc": "http://graphrag-ecc:8001", "chat_history_api": "http://chat-history:8002"}

    def test_a_globaldesigner_keeps_the_service_addresses(self):
        data = {"chunker": "markdown", "ecc": self.CURRENT["ecc"]}
        ui._check_service_addresses(["globaldesigner"], data, dict(self.CURRENT), carry_over=True)
        self.assertEqual(data, {"chunker": "markdown", **self.CURRENT})

    def test_a_globaldesigner_cannot_change_a_service_address(self):
        for key in ("ecc", "chat_history_api"):
            with self.subTest(key=key), self.assertRaises(ui.HTTPException) as ctx:
                ui._check_service_addresses(["globaldesigner"], {key: "http://example.test"},
                                            dict(self.CURRENT), carry_over=False)
            self.assertEqual(ctx.exception.status_code, 403)

    def test_a_superuser_can_change_a_service_address(self):
        data = {"ecc": "http://ecc.example.test:8001"}
        ui._check_service_addresses(["superuser"], data, dict(self.CURRENT), carry_over=True)
        self.assertEqual(data, {"ecc": "http://ecc.example.test:8001"})


class TestEncryptionKeyRoles(unittest.TestCase):
    def test_a_chosen_key_needs_a_superuser(self):
        from app.routers import encryption
        self.assertEqual(encryption._key_roles("a2V5"), {"superuser"})
        self.assertEqual(encryption._key_roles(None), {"superuser", "globaldesigner"})

if __name__ == "__main__":
    unittest.main()
