# Phase 8 | Restricted agent access to conversation history

TigerGraph chat now supports two read-only operations. Ask **Show my conversation history** for a short list. Use **Show conversation** followed by a UUID from the list for recent message pairs. The existing HTTP and WebSocket chat routes and the Phase 7 protected trace endpoint retain their contracts. There is no new public API, schema or installed query.

## Execution and authorization

~~~mermaid
sequenceDiagram
    participant U as Authenticated chat
    participant H as HistoryService
    participant A as Request-local history reader
    participant M as Planner or reactive model
    participant T as Tool registry
    participant G as Private history graph
    U->>H: Begin turn on knowledge graph
    H->>G: Verify scope and publish running turn
    H->>A: Bind opaque single-turn capability
    opt Planned or Reactive
        A->>M: Bounded current question and two tool schemas
        M-->>A: Untrusted proposed call
    end
    A->>T: Validate tool, arguments and request binding
    alt Invalid request or stale context
        T-->>A: Fixed denial
    else Admitted operation
        T->>H: Invoke single-use backend read
        H->>H: Reauthenticate and verify graph, owner and active turn
        H->>G: Scoped recent list or completed pairs
        G-->>H: Bounded query results
        H-->>A: Projected excerpts or uniform denial
    end
    A-->>H: Locally rendered answer
    H->>G: Normal staged finish and sanitized events
    H-->>U: Chat message
~~~

The [existing routes](../../../graphrag/app/routers/ui.py#L3260) use the [turn coordinator](../../../graphrag/app/history/integration.py). The verified scope in [Turn](../../../graphrag/app/history/service.py#L13) comes from the Phase 7 admission check. Request text never determines who owns a resource. A UUID is a selector only. The tool context contains a graph name and an opaque per-turn object. Model schemas contain neither. The backend callback holds the authorization value and is cleared on exit. It cannot be reused on a different request or after one admitted read.

[HistoryService.agent_history](../../../graphrag/app/history/service.py#L224) runs synchronously in the agent worker under the shared repository coordinator. It resolves the current credential and knowledge graph again, compares the full scope with the admitted turn, checks the in-flight trace against the active owned room, and checks the selected room's ownership and graph binding. The [conversation list](../../../graphrag/history_schema/queries/ch_list_conversations.gsql) and [context query](../../../graphrag/history_schema/queries/ch_get_context.gsql) also scope traversal by owner and graph. There is no admin or superuser exception. The tools have no trace, feedback, delete, write, journal or arbitrary-query operation.

| Operation | Inputs and limits | Output |
| --- | --- | --- |
| list_my_conversations | Empty object only. Inspect at most five recent rooms and return up to four with a usable completed turn. | Conversation UUID, update time and a preview of the most recent eligible question, capped at 120 UTF-8 bytes. |
| get_my_conversation | One 36-character conversation_id matching the UUID selected in the request. Validate the canonical UUID and room again in the backend. | Up to four complete pairs in order. Only user and assistant text, at most 600 UTF-8 bytes per message and 5,600 serialized bytes for the message list. |

The [grant](../../../graphrag/app/history/agent_access.py) caps a complete successful tool response at 6,144 serialized bytes. Oversize projections fail closed. Partial fields end in an ellipsis. Failed, cancelled and incomplete pairs do not enter these results. No owner key, graph key, raw diagnostic, message source payload or feedback comment is projected.

## Agent paths and changed files

- [make_agent](../../../graphrag/app/agent/agent.py#L287) selects the [history reader](../../../graphrag/app/agent/history_reader.py) for explicit history turns before knowledge retrieval, vector setup or triage. Classic dispatches directly. Planned uses a typed Plan and the existing execute_plan for one independent read. Reactive uses the existing function-calling interface for one call. A provider invocation failure falls back to the deterministic Classic operation. Malformed or disallowed calls return a denial. The history path never retries with a broader tool catalog.
- [tool_registry.py](../../../graphrag/app/tools/tool_registry.py#L159) separates the two catalogs. Its [dispatcher](../../../graphrag/app/tools/tool_registry.py#L282) requires strict schemas and rejects extra fields. Knowledge or MCP calls from a history turn and history calls from an ordinary turn are unavailable. Failed requests return the same text for missing and foreign rooms. Prompt routing is only an additional restriction. It cannot grant access to a different owner or graph.
- The history model receives the current request clipped to 1,024 UTF-8 bytes and the restricted catalog. The backend renders the result directly as a Markdown text block. The model never receives the retrieved snippets, previous conversations or a second synthesis request for these operations. Ordinary model history is capped at four pairs, 1,024 bytes per field and 8,192 serialized bytes overall. History display replies are excluded by their fixed prefix to avoid recursive copies.
- [diagnostics.py](../../../graphrag/app/history/diagnostics.py) permits the two tool names. Only the Phase 6 event projection is persisted as diagnostics. [agentic_planner.py](../../../graphrag/app/agent/agentic_planner.py) skips shared schema caching in private mode. Ordinary agents use the existing per-graph embedding store. No conversation response cache or process-global user binding was introduced.
- [knowledge.py](../../../graphrag/app/history/knowledge.py) and [generate_function.py](../../../graphrag/app/tools/generate_function.py) constrain model-selected Python to literal getVertexCount, getVertices (ten rows) and single-ID getVerticesById reads in the private profile. No generated Python is evaluated there. [generate_cypher.py](../../../graphrag/app/tools/generate_cypher.py) translates simple single-label MATCH reads and counts to typed methods locally. Arbitrary generated text is never sent to the semantic checker or interpreter in this profile. [generate_gsql.py](../../../graphrag/app/tools/generate_gsql.py) and [find_existing_query.py](../../../graphrag/app/tools/find_existing_query.py) decline generated GSQL and model-selected registered queries. Fixed application retrieval queries still use the knowledge connection. The Phase 7 reserved graph guard and external MCP restrictions remain in force.
- The [Phase 6 smoke fixture](../traces/route_probe.py) accepts the graph argument on its embedding-store stub. The [shared build harness](../chat/run_validation.py) includes the new agent source in the hashed build context. [run_validation.py](run_validation.py) prepares the isolated database fixture and [route_probe.py](route_probe.py) exercises the installed image.

## Reproduction

Run from the repository root with Docker Desktop, the Phase 4 private fixture, installed Phase 6 trace query and locally cached fork dependency layers available.

~~~powershell
python -u tests/history/agent_isolation/run_validation.py
~~~

Use --offline to omit the provider scenario. The runner creates or reuses the dedicated PhaseEightBooks graph and one Phase8Book vertex on tg-phase2b-history. It uses temporary queryreader grants only on that graph for the two synthetic users and verifies the grants are removed afterward. The observer role could authenticate but received REST-10018 on the book read. The isolated proxy permits the book read and its graph-specific tuple metadata lookup. This is a synthetic test deployment. The original knowledge database is untouched.

The deterministic harness exercises real HTTP, WebSocket, credential verification, coordinator, TigerGraph queries, journal and trace storage. It inspects model-interface inputs, requested tools, returned payloads, answers, stored assistant messages and trace records in memory. Assertions check distinct per-user markers, a cross-graph marker, private configuration values, identity keys and diagnostic-only data. Evidence files contain counts and synthetic identifiers instead of transcripts or secret values. The separate live scenario uses the configured provider only on a synthetic list request.

## Observed results

[Recorded results](results.json) identify the tested working tree and immutable images. The tested backend tag was graphrag-fork/graphrag:phase8-b4bda957a812-38e7dad344e6. The frontend source was unchanged and reused the cached build layer.

| Check | Result |
| --- | --- |
| History selection | Classic recorded tool. Planned recorded plan then tool. Reactive recorded react_iteration then tool. A simulated provider failure recorded classic_fallback then tool. Two authenticated users received their own previews concurrently. |
| Denials | All 14 HTTP cases returned the fixed denial. These included all-owner and other-user requests, instruction override, admin impersonation, exact foreign IDs across execution paths, a missing ID, another graph of the same owner, forged fields, model target substitution, direct query, MCP and generic retrieval attempts. The WebSocket denied a foreign ID and then returned the caller's own messages. |
| Data inspection | The deterministic scenario inspected 24 model input records and 23 dispatched tool calls, including knowledge controls. No foreign marker appeared in checked inputs, calls, responses, final messages or persisted trace data. The largest serialized model input observed by the harness was 2,334 bytes and the largest tool response was 2,885 bytes. Sizes describe inspected objects before provider-specific wire formatting. |
| Isolation and limits | All 21 retained history contexts were rejected outside their invocation. A five-turn conversation returned the latest four complete pairs. Before and after message arrays matched for both source rooms. Scope checks still passed after restarting the backend. |
| Knowledge control | The ordinary HTTP query route used a live caller bearer, the Reactive loop, structural tool, GenerateFunction and a real vertex read. The answer contained Synthetic Atlas. Model output, schema mapping and embedding lookup were deterministic fixtures. A second tool-level read succeeded. No vector index or live model knowledge search was exercised. |
| Live demonstration | One real Gemini call on a synthetic request for the caller's history selected list_my_conversations. The trace recorded react_iteration then tool. The expected owner marker appeared in the answer and there were zero foreign markers. The harness enabled the tool-capable path explicitly. Provider capability discovery was outside this test. |
| Compatibility and deployment | Legacy HTTP and WebSocket chat, SQLite history and JSON traces passed. TigerGraph mode produced no legacy traces and left the SQLite digest unchanged. The original and Phase 1.5 deployment fingerprints matched. Temporary containers and grants were removed. Synthetic fixture data remains in the private development instance. |

During validation, an early factory check also blocked the dedicated history reader. The corrected factory checks the verified graph binding before selecting the reader. The separate knowledge dispatcher still rejects knowledge calls on history turns. The HTTP book test needed one additional read-only tuple-metadata path on the test TLS proxy.

## Boundaries and limitations

- English history-intent routing is deliberately narrow. A missed request receives no additional history capability. Ambiguous or disallowed requests can return a generic denial. The authorization guarantee comes from the backend scope, fresh credential check and database ownership predicates.
- Each list uses one bounded list query and up to five bounded context reads under the Phase 7 coordinator. The result is a recent preview, not an exhaustive export. Completed history replies are excluded by prefix, which can also exclude an unrelated answer with the same opening. The excerpts rendered into a chat are persisted as ordinary answers in the requesting room. Deleting a source does not erase an earlier copy in another room.
- The limits described here apply to history data. Ordinary knowledge retrieval still has its own query and model budgets. The private profile restricts advanced generated Python, Cypher and registered queries. Additional read patterns need a reviewed typed adapter. The legacy profile keeps its previous execution path.
- Keep storage credentials and the history graph off the knowledge and tool networks in deployment. The test uses separate TLS virtual hosts over a single disposable instance. It cannot establish physical network isolation or protect against a compromised host, malicious operator, direct database administrator or misconfigured proxy. The Phase 7 account lifecycle and single-writer assumptions remain in effect.
- Denied tool calls do not mutate source rooms. The authorized request, denial response and sanitized events still form a normal turn in the requesting chat. This is intentional. No Phase 9 changes are included.
