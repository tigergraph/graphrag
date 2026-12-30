# Phase 6 — Execution trace persistence

The existing chat routes write protected diagnostics to the private TigerGraph history graph when `HISTORY_BACKEND=tigergraph`. Each turn reuses the Phase 5 begin and finish protocol, `CH_Trace` and `CH_TraceStep`. The updated `ch_get_trace` query was installed on the disposable development instance.

## Collection and source map

| Source | Existing collection | TigerGraph diagnostics |
| --- | --- | --- |
| [Classic agent](../../../graphrag/app/agent/agent.py) | `question_for_agent` consumes the LangGraph stream and records prior node state, node output, timings and per-node usage. `_last_agent_steps` preserves completed steps on failure. | Records recognized node names, durations, usage and retrieval counts or method where available. |
| [Agentic entry](../../../graphrag/app/agent/agentic_agent.py) and [Planned orchestration](../../../graphrag/app/agent/agentic_graph.py) | Agentic starts a usage collector and runs triage. `run_agentic` collects plans, retries, tool traces and synthesis. The legacy capture can include text, schema and model inputs. | Records triage, plan, replan, fallback and synthesis. The stored engine reflects the path that ran, including a fallback to Classic. |
| [Planned tool executor](../../../graphrag/app/agent/agentic_executor.py) | `_run_step` collects tool arguments, results, query attempts, timing and usage. | Records a known tool label, outcome flag, timing, usage delta and retrieval count. |
| [Reactive orchestration](../../../graphrag/app/agent/agentic_react.py) | `run_react` records a reasoning preview, tool arguments and summaries in the legacy trace. | Records each model iteration and each tool call separately, using disjoint usage intervals. |
| [Diagnostics policy](../../../graphrag/app/history/diagnostics.py) and [turn integration](../../../graphrag/app/history/integration.py) | Phase 5 recorded basic trace state. | A per-turn recorder collects explicitly typed observations in the agent worker. `execute_turn` freezes the recorder before submitting the diagnostic payload for publication. |
| [Staged store](../../../graphrag/app/history/store.py) and [GSQL lookup](../../../graphrag/history_schema/queries/ch_get_trace.gsql) | The staged store can write summaries and steps. The original query resolves a trace by assistant message. | Writes the versioned summary and native usage columns, verifies the published result, and supports a terminal answerless trace keyed by its user message. |
| [UI routes](../../../graphrag/app/routers/ui.py), [history service](../../../graphrag/app/history/service.py), [response adapter](../../../graphrag/app/history/adapters.py) and [Trace Logs](../../../graphrag-ui/src/pages/TraceLogs.tsx) | The legacy endpoint reads a trace file after role and ownership checks. | The same path verifies the role, ownership and graph incarnation before fetching the TigerGraph trace. The response retains the legacy envelope and adds status and truncation fields. |

## Publication and lookup

```mermaid
sequenceDiagram
    participant C as Chat client
    participant R as Existing chat route
    participant A as Classic, Planned or Reactive agent
    participant S as Trace recorder
    participant H as Private TigerGraph history
    C->>R: Authenticated question
    R->>H: Begin turn and publish RUNNING trace
    R->>A: Execute with authorized context
    A->>S: Observe node and tool outcomes, durations and counters
    alt Agent returns or fails
        R->>S: Freeze allowlisted events
        R->>H: Stage and verify assistant message and ordered trace
        H-->>R: Committed receipt
        R-->>C: Answer and display citations
    else Client disconnects before finish
        R->>S: Freeze observed events
        R->>H: Publish CANCELLED trace linked to its question
    end
    C->>R: GET /ui/trace/{message_id}
    R->>H: Resolve owner-scoped terminal trace after role check
    H-->>R: Unexpired trace and ordered steps
    R-->>C: Protected trace response
```

TigerGraph's clock enforces the existing 30-day expiry. `ch_get_trace` validates the active conversation, graph scope, question and answer links, trace state and contiguous step ordinals. The optional `by_question` selector applies only to a verified user message belonging to a failed or cancelled turn with no answer. The HTTP path takes a message ID and derives the owner and scope in the backend. Protected responses use `Cache-Control: private, no-store`.

Agent failures store a generic assistant error and previously observed events. Disconnects can preserve partial events without creating an assistant message. A finish already dispatched for publication can complete after a disconnect. Deletion terminalizes the active trace and hides it under its conversation tombstone. A replacement writer can recover a staged finish with its sanitized diagnostic payload. The next authorized turn reconciles an orphaned begin with reason `interrupted`. An unexpected exit can lose observations that only existed in memory.

## Sanitization and bounds

- The recorder accepts fixed labels, bounded nonnegative timing and usage values, tool outcomes and counts. Prompts, plan text, hidden reasoning, tool arguments and results, generated queries, provider details and raw exceptions are excluded. Unknown tool names become `restricted_tool`. Dynamic progress text is replaced with a fixed user-facing message in TigerGraph mode.
- The recorder keeps at most 64 events in order and counts omitted events. Usage totals include valid events beyond the display cap. Citation matching checks at most 256 candidates and retains at most 32 display labels. The store independently limits the summary to 32 KiB, aggregate trace data to 256 KiB and a journal plan to 1 MiB.
- Citation labels such as `Source 2` match selected references to retrieved evidence in retrieval order. Raw evidence IDs and text stay out of public and protected diagnostic data. The TigerGraph chat message carries the answer and safe citation labels. Arbitrary graph and table tool results are excluded from persisted message sources and the journal.
- The user question and assistant answer are conversation messages. The protected response reads those existing fields for the Trace Logs view. Earlier diagnostic formats are excluded from the TigerGraph endpoint's diagnostic projection.
- A fresh global superuser check is required even for the owner. The global role grants no access to another owner's trace. Current graph enrollment, graph authorization, deletion and expiry still apply.

## Rebuild and validation

```powershell
python -u tests/history/traces/run_validation.py --install
python -u tests/history/traces/run_validation.py
```

Use `--install` the first time on the disposable instance. The [runner](run_validation.py) compiles only the updated trace query and checks the private development network first. It builds the current working-tree backend and frontend with unique tags, runs the backend by image ID over real local HTTP and WebSocket connections, and preserves the prior Phase 5 results. The backend talks to the private instance through HTTPS. The configured provider smoke test uses a synthetic no-retrieval greeting and temporary backend-only provider configuration.

The [route probe](route_probe.py) uses the Classic stream consumer, Planned executor and Reactive loop with deterministic model and tool inputs. It checks synthetic secret canaries in public replies, progress frames, protected JSON, persisted vertices and every outbound mutation containing journal plans. The [results](results.json) capture the image IDs and observed checks. The independent [Phase 3A validation](../queries/verify.py) also passed authorization, trace order, expiry boundary and slash-containing step-ID tests against the updated query.

| Check | Observed result |
| --- | --- |
| Event order | Classic returned `entry → supportai → generate_answer`. Planned returned `plan → tool → answer`. Reactive returned `react_iteration → tool → tool → answer`. |
| Sanitization | None of the six canaries appeared in 114 mutation batches, including 18 prepared journal plans, or in the checked responses and stored rows. The public answer retained a matched citation label. |
| Limits and retention | The 72-event fixture retained 64 steps, reported eight omitted, and kept the full observed usage total. Authorized access returned `404` when the fixture trace expired or its conversation was deleted. |
| Authorization | The owner with the global superuser role could open the trace. The ordinary owner received `403`. A superuser trying to view another owner's trace received `404`. |
| Failure, cancellation and restart | A failed Planned turn kept its first two events. Closing the WebSocket left an answerless cancelled trace accessible via its question ID. After a lost finish response, a replacement writer recovered all three published Classic steps. An interrupted begin became an answerless cancelled trace on retry. |
| Live provider | The configured provider completed the no-retrieval Agentic triage greeting. The protected trace recorded the triage event and 610 observed tokens. |
| Legacy and deployment | The legacy run wrote one trace JSON and two SQLite messages. The TigerGraph runs created zero trace JSON files and kept the SQLite hash unchanged. The original and Phase 1.5 backend, history and database container IDs and start times matched. |

An early disconnect test exposed a race between a WebSocket progress send and the disconnect watcher. A closed progress send now settles the turn through the cancellation path. The rerun verified answerless lookup and retained events. The frontend compiled successfully, with Vite CSS and bundle-size warnings.

Phase 6 retains the single-writer requirement and the [Phase 4 fence procedure](../service/README.md#writer-fencing-and-recovery). The suite uses synthetic knowledge data and does not exercise live retrieval over user documents.
