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

import logging
import os

from common.llm_services import LLM_Model
from common.llm_services.capabilities import gemini_minimal_thinking, gemini_temperature
from langchain_google_genai import ChatGoogleGenerativeAI

from common.logs.log import req_id_cv
from common.logs.logwriter import LogWriter

logger = logging.getLogger(__name__)


class _ChatGoogleGenerativeAIWithoutAFC(ChatGoogleGenerativeAI):
    """Keep tool execution under GraphRAG's orchestrators.

    The Google Gen AI SDK enables automatic function calling (AFC) by
    default. GraphRAG already owns the tool loop, so allowing the SDK to run
    functions can bypass planning, tracing, and the configured step order.
    ``_prepare_request`` is shared by normal, structured, streaming, and
    tool-bound calls, making this the single place to disable AFC.
    """

    def _prepare_request(self, *args, **kwargs):
        kwargs["automatic_function_calling"] = {"disable": True}
        return super()._prepare_request(*args, **kwargs)


class GoogleGenAI(LLM_Model):
    def __init__(self, config):
        super().__init__(config)
        for auth_detail in config["authentication_configuration"].keys():
            os.environ[auth_detail] = config["authentication_configuration"][
                auth_detail
            ]

        model_name = config["llm_model"]
        model_kwargs = config.get("model_kwargs") or {}
        llm_kwargs = {"model": model_name, "timeout": None, "max_retries": 2}
        temperature = gemini_temperature(model_name, model_kwargs.get("temperature", 0))
        if temperature is not None:
            llm_kwargs["temperature"] = temperature
        # Gemini 3 and later reason at the model's default thinking level;
        # the LLM config's model_kwargs "thinking_level" (minimal, low,
        # medium, high) sets it. Earlier models take no thinking level.
        level = model_kwargs.get("thinking_level")
        if level and not str(model_name).lower().startswith(("gemini-1", "gemini-2")):
            llm_kwargs["thinking_level"] = level
        self.llm = _ChatGoogleGenerativeAIWithoutAFC(**llm_kwargs)
        self.prompt_path = config["prompt_path"]
        LogWriter.info(
            f"request_id={req_id_cv.get()} instantiated GoogleGenAI model_name={model_name}"
        )

    def _light_llm(self):
        """Gemini 3 and later take a thinking level ("minimal" only on the
        models that accept it); Gemini 2.5 takes a thinking budget (2.5 Pro
        needs at least 128). Earlier models do not reason."""
        name = str(self.config.get("llm_model", "")).lower()
        if name.startswith("gemini-2.5"):
            return self.llm.bind(thinking_budget=128 if "pro" in name else 0)
        if name.startswith("gemini-") and not name.startswith(("gemini-1", "gemini-2")):
            return self.llm.bind(thinking_level="minimal" if gemini_minimal_thinking(name) else "low")
        return self.llm
