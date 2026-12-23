"""A question without an answer tells the user how to ask again."""
import unittest

try:
    from common.utils.user_messages import ANSWER_FAILED, NO_ANSWER, RETRY_HINT
    from common.llm_services.base_llm import LLM_Model
    from routers import ui
except Exception as exc:  # needs the app environment
    raise unittest.SkipTest(f"app environment unavailable: {exc}")


class TestNoAnswerMessages(unittest.TestCase):
    def test_messages_ask_for_more_specific_information(self):
        for message in (NO_ANSWER, ANSWER_FAILED):
            self.assertIn("more specific information or a narrower scope", message)
        self.assertIn("rephrase your question with more specific information",
                      ui._agent_error_text(RuntimeError("x")))

    def test_messages_do_not_expose_internals(self):
        for message in (NO_ANSWER, ANSWER_FAILED, ui._agent_error_text(RuntimeError("x"))):
            for word in ("schema mapping", "search)", "corpus", "context"):
                self.assertNotIn(word, message.lower() if word != "search)" else message)

    def test_answer_prompts_ask_to_rephrase_when_not_answered(self):
        self.assertIn("ask the user to rephrase it with more specific information",
                      LLM_Model._CHATBOT_RESPONSE_SYSTEM)

    def test_answer_prompt_separates_direct_support_from_general_guidance(self):
        prompt = LLM_Model._CHATBOT_RESPONSE_SYSTEM
        self.assertIn("directly supports the core of the question", prompt)
        self.assertIn("is related material, not direct support", prompt)
        self.assertIn("General guidance (not from the knowledge graph)", prompt)
        self.assertIn("the knowledge graph has no record of it", prompt)
        self.assertIn("When the tool results do not answer the question",
                      LLM_Model._AGENTIC_AGENT_SYSTEM)

    def test_a_comparison_of_stated_facts_is_answered(self):
        # An assessment that no passage states is still supported when the
        # passages state the facts it rests on.
        prompt = LLM_Model._CHATBOT_RESPONSE_SYSTEM
        self.assertIn("compare, relate, calculate, rank or assess facts is directly "
                      "supported when the contexts state those facts", prompt)
        self.assertIn("state the conclusion", prompt)
        self.assertIn("Say which of the asked facts", prompt)


if __name__ == "__main__":
    unittest.main()
