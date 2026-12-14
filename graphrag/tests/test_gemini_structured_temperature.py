"""Gemini 3 models before 3.6 use temperature 1.0 or higher; newer Gemini
models get no sampling settings."""
import types
import unittest

try:
    from common.llm_services.base_llm import LLM_Model
    from common.llm_services.capabilities import (
        gemini_ignores_sampling, gemini_loops_below_default_temperature,
    )
    from common.py_schemas import Plan
except ImportError as exc:  # needs the app environment
    raise unittest.SkipTest(f"app environment unavailable: {exc}")


class _FakeChat:
    """A chat model with a temperature, as LangChain chat models have."""

    def __init__(self, temperature):
        self.temperature = temperature
        self.used = None

    def model_copy(self, update):
        copy = _FakeChat(update.get("temperature", self.temperature))
        return copy

    def with_structured_output(self, schema, **kw):
        outer = self
        return types.SimpleNamespace(invoke=lambda m: (setattr(_FakeChat, "last", outer), Plan())[1])


def _svc(model, temperature=0):
    svc = object.__new__(LLM_Model)
    svc.llm, svc.config = _FakeChat(temperature), {"llm_model": model}
    return svc


class TestRule(unittest.TestCase):
    def test_gemini_3_models_match(self):
        for m in ("gemini-3.5-flash", "gemini-3-pro", "models/gemini-3.5-flash", "Gemini-3.1-Pro"):
            self.assertTrue(gemini_loops_below_default_temperature(m), m)

    def test_other_models_do_not(self):
        for m in ("gemini-2.5-flash", "gpt-5.4-mini", "o3", "claude-sonnet-4", "llama3.1", "", None,
                  "gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash", "gemini-4-argon"):
            self.assertFalse(gemini_loops_below_default_temperature(m), m)


class TestSamplingIgnored(unittest.TestCase):
    """Gemini 3.5 Flash-Lite, 3.6 and later ignore temperature, top_p and top_k."""

    NEW = ("gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash",
           "models/gemini-3.8-flash", "gemini-4-argon", "gemini-4-carbon", "Gemini-4-Hydrogen")
    OLD = ("gemini-3.5-flash", "gemini-3.1-pro-preview", "gemini-3-pro", "gemini-2.5-flash",
           "gemini-flash-latest", "gpt-5.4-mini", "", None)

    def test_rule(self):
        for m in self.NEW:
            self.assertTrue(gemini_ignores_sampling(m), m)
        for m in self.OLD:
            self.assertFalse(gemini_ignores_sampling(m), m)

    def test_genai_service_temperature_per_model(self):
        from unittest import mock
        try:
            from common.llm_services import google_genai_service as gs
        except ImportError as exc:
            self.skipTest(f"google genai unavailable: {exc}")
        cases = (("gemini-3.8-flash", 0, None), ("gemini-4-argon", 0, None),
                 ("gemini-3.5-flash", 0, 1.0), ("gemini-3.5-flash", 1.2, 1.2),
                 ("gemini-2.5-flash", 0, 0))
        for model, configured, sent in cases:
            config = {"llm_model": model, "model_kwargs": {"temperature": configured},
                      "authentication_configuration": {}, "prompt_path": "./"}
            with mock.patch.object(gs, "_ChatGoogleGenerativeAIWithoutAFC") as chat:
                gs.GoogleGenAI(config)
            self.assertEqual(chat.call_args.kwargs.get("temperature"), sent, model)
            self.assertEqual("temperature" in chat.call_args.kwargs, sent is not None, model)

    def test_vertex_service_drops_sampling_for_new_models(self):
        import sys
        from unittest import mock
        from common.llm_services.google_vertexai_service import GoogleVertexAI
        for model, kept in (("gemini-3.8-flash", {}), ("gemini-3.5-flash", {"temperature": 1.0, "top_p": 0.9})):
            vertex = mock.MagicMock()
            config = {"llm_model": model, "model_kwargs": {"temperature": 0, "top_p": 0.9},
                      "authentication_configuration": {}, "prompt_path": "./"}
            with mock.patch.dict(sys.modules, {"langchain_google_vertexai": vertex}):
                GoogleVertexAI(config)
            kwargs = vertex.VertexAI.call_args.kwargs
            self.assertEqual({k: v for k, v in kwargs.items() if k in ("temperature", "top_p")}, kept, model)

    def test_structured_call_keeps_the_model(self):
        for model in ("gemini-3.8-flash", "gemini-4-argon"):
            svc = _svc(model, None)
            self.assertIs(svc.with_structured_temperature(svc.llm), svc.llm, model)


class TestStructuredCalls(unittest.TestCase):
    def test_gemini_3_structured_call_uses_1(self):
        svc = _svc("gemini-3.5-flash", 0)
        svc.invoke_structured([("user", "q")], Plan, caller_name="agentic_plan")
        self.assertEqual(_FakeChat.last.temperature, 1.0)
        self.assertEqual(svc.llm.temperature, 0)  # the service model (answers, ECC) is unchanged

    def test_higher_temperature_is_kept(self):
        svc = _svc("gemini-3.5-flash", 1.2)
        self.assertIs(svc.with_structured_temperature(svc.llm), svc.llm)

    def test_other_models_keep_their_temperature(self):
        for model in ("gpt-5.4-mini", "gemini-2.5-flash", "claude-sonnet-4"):
            svc = _svc(model, 0)
            self.assertIs(svc.with_structured_temperature(svc.llm), svc.llm, model)


class TestDeepAgent(unittest.TestCase):
    def _built_model(self, model):
        from unittest import mock
        try:
            from deep_agent import agent as da
        except ImportError as exc:
            self.skipTest(f"deep agent unavailable: {exc}")
        svc = _svc(model, 0)
        agent = object.__new__(da.DeepGraphRAGAgent)
        agent.llm, agent.graphname, agent.user, agent._graphrag_cfg = svc, "g", "", None
        agent.use_cypher = False
        groups = {"graphrag": [], "tigergraph": [], "mcp": [], "registered": []}
        settings = types.SimpleNamespace(subagents=False, long_term_memory=False, show_thinking=False)
        env = types.SimpleNamespace(use_cypher=False, user_question="")
        with mock.patch.object(da, "build_tools", return_value=groups), \
                mock.patch.object(da, "agent_settings", return_value=settings), \
                mock.patch.object(da.DeepGraphRAGAgent, "_instructions", return_value=("", "")), \
                mock.patch("deepagents.create_deep_agent", side_effect=lambda **kw: kw["model"]):
            return svc, agent.build(env, {}, None, None)

    def test_gemini_3_deep_agent_uses_1(self):
        svc, built = self._built_model("gemini-3.5-flash")
        self.assertEqual(built.temperature, 1.0)
        self.assertEqual(svc.llm.temperature, 0)

    def test_other_models_keep_their_temperature(self):
        svc, built = self._built_model("gpt-5.4-mini")
        self.assertIs(built, svc.llm)


if __name__ == "__main__":
    unittest.main()
