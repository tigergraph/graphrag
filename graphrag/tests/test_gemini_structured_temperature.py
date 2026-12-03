"""Gemini 3 structured calls and the Deep Agent use temperature 1.0."""
import types
import unittest

try:
    from common.llm_services.base_llm import LLM_Model
    from common.llm_services.capabilities import gemini_loops_below_default_temperature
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
        for m in ("gemini-2.5-flash", "gpt-5.4-mini", "o3", "claude-sonnet-4", "llama3.1", "", None):
            self.assertFalse(gemini_loops_below_default_temperature(m), m)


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
        settings = types.SimpleNamespace(subagents=False, long_term_memory=False)
        env = types.SimpleNamespace(use_cypher=False)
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
