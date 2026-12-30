"""A single isolated history step, with no knowledge connection or second model pass."""
from dataclasses import dataclass, field
from time import monotonic

from langchain_core.messages import HumanMessage, SystemMessage

from agent.Q import DONE, Q
from agent.agentic_executor import _usage_since, execute_plan
from agent.agentic_planner import _catalog_text
from common.llm_services.base_llm import start_usage_collection, reset_usage_collection
from common.py_schemas import GraphRAGResponse, Plan
from history import agent_access as access
from history.diagnostics import observe, trace_engine
from tools import tool_registry

SYSTEM = ("Choose one read-only history tool for the request. Use list_my_conversations for recent "
          "history and get_my_conversation only for a conversation UUID in the request. "
          "Return one tool call, without extra arguments.")


@dataclass(frozen=True)
class HistoryContext:
    graphname: str
    history_token: object = field(repr=False)

    def emit(self, _):
        # No model rationale or tool input on the progress channel.
        pass


def render(context):
    if "recent_conversations" in context:
        rows = [f'{r["updated"]}  {r["conversation_id"]}  {r["preview"]}'
                for r in context["recent_conversations"]]
    else:
        rows = [f'{r["role"].title()}: {r["text"]}' for r in context["recent_messages"]]
    # Render stored text as inert text in the Markdown client.
    body = "\n".join(" ".join(line.split()).replace("```", "'''") for line in rows)
    return access.PREFIX + " (recent excerpts)\n\n" + (
        "```text\n" + body + "\n```" if body else "No recent completed turns to display.")


class HistoryReader:
    engine_note = None

    def __init__(self, grant, llm, style, websocket):
        self.ctx = HistoryContext(grant.graph, grant.token)
        self.llm = llm
        self.style = style
        self.q = Q() if websocket is not None else None

    def _call(self, name, args):
        start = monotonic()
        result = tool_registry.run(name, args, self.ctx)
        observe("tool", monotonic() - start, kind="tool", tool=name, ok=result["ok"])
        return result["context"] if result["ok"] else None

    def _read(self, question, grant):
        if self.style != "classic":
            start = monotonic()
            planned = self.style == "planned"
            messages = [SystemMessage(content=SYSTEM), HumanMessage(content=access.clip(question, 1024))]
            try:
                if planned:
                    messages[0] = SystemMessage(content=SYSTEM + "\n" + _catalog_text(self.ctx))
                    plan = self.llm.invoke_structured(messages, Plan, caller_name="history_plan",
                                                      max_output_tokens=1024)
                else:
                    reply = self.llm.invoke_with_tools(messages, tool_registry.lc_tools_spec(self.ctx),
                                                       caller_name="history_react")
            except Exception:
                # A model failure cannot widen the catalog or bypass validation.
                observe("classic_fallback", monotonic() - start, usage=_usage_since(0))
                trace_engine("classic")
            else:
                observe("plan" if planned else "react_iteration", monotonic() - start,
                        kind="plan" if planned else "model", usage=_usage_since(0))
                if planned:
                    reads = [s for s in plan.steps if s.kind != "answer"]
                    if (len(reads) != 1 or len(plan.steps) > 2 or reads[0].arg_bindings
                            or reads[0].depends_on or not reads[0].tool):
                        return None
                    results, _ = execute_plan(plan, self.ctx)
                    row = results[reads[0].id]
                    return row.context if row.ok else None
                calls = reply.tool_calls
                if len(calls) != 1 or getattr(reply, "invalid_tool_calls", None):
                    return None
                return self._call(calls[0].get("name"), calls[0].get("args"))
        return self._call(grant.name, grant.args)

    def question_for_agent(self, question, conversation=None):
        start_usage_collection()
        try:
            trace_engine(self.style)
            grant = access.current()
            if self.q:
                self.q.put("Looking up the conversation history")
            result = self._read(question, grant) if grant and grant.matches(self.ctx) else None
            return GraphRAGResponse(natural_language_response=render(result) if result else access.DENIED,
                                    answered_question=bool(result), response_type="message", query_sources={})
        finally:
            if self.q:
                self.q.put(DONE)
            reset_usage_collection()
