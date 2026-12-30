# Phase 5 — Conversation persistence

GraphRAG uses the existing Go service and SQLite by default. With `HISTORY_BACKEND=tigergraph`, the existing UI chat and history routes use the Phase 4 service, installed Phase 3A queries and Phase 3B staged journal on the private history graph.

## Source map

| Source | Phase 5 responsibility |
| --- | --- |
| [UI routes](../../../graphrag/app/routers/ui.py) | `conversation_route_auth` selects the verifier. `graph_query` and `chat` dispatch to the TigerGraph route adapters. The existing user, conversation, feedback and delete endpoints select the same backend as chat. Login and graph listing use the verified scope in TigerGraph mode. |
| [Turn adapter](../../../graphrag/app/history/integration.py) | `execute_turn` awaits the durable begin before running the agent and awaits terminal publication before returning an answer. It maps failures to public errors and keeps the trace payload limited to lifecycle fields. `until_disconnected` drains pending writes and records cancellation on disconnect. |
| [History service](../../../graphrag/app/history/service.py) | `open_chat_turn` resolves scope, verifies the conversation and parent, checks committed receipts, loads context, and holds a process-local claim for the agent turn. `close_chat_turn` finishes that claim. `conversation_history`, `user_history`, `change_feedback`, and `delete_chat` authorize and hand off to the shared repository. |
| [Identity](../../../graphrag/app/history/identity.py) and [repository](../../../graphrag/app/history/repository.py) | Run fresh caller authentication and graph access verification against the knowledge authority. Apply the operator's principal and graph incarnation mappings, then validate owner attributes and the reverse ownership edge. |
| [Staged store](../../../graphrag/app/history/store.py) | Reuse journal reservation, materialization, verification, publication and receipt compaction. Deletion terminalizes an active trace and question in the same staged operation. Readback permits up to two ULPs of serialization variation for duration fields and preserves exact checks for the remaining fields. |
| [Pagination](../../../graphrag/app/history/pagination.py) and [response adapters](../../../graphrag/app/history/adapters.py) | Return the existing array and message formats. Cursor signatures bind the keyset boundary to the owner and graph scope, and to the conversation ID for message reads. The adapter returns messages in sequence order. |
| [Frontend history restore](../../../graphrag-ui/src/actions/ActionProvider.tsx) | Gives restored answer bubbles their conversation ID so feedback after refresh targets the same conversation and message. |

## Execution flow

```mermaid
sequenceDiagram
    participant C as HTTP or WebSocket client
    participant R as Existing UI route
    participant S as HistoryService
    participant K as Knowledge TigerGraph
    participant H as Private history TigerGraph
    participant A as GraphRAG agent
    C->>R: Credentials, graph, conversation selector, question
    R->>S: Admit turn
    S->>K: Verify caller and current schema access
    S->>H: Validate scope and owner, read current context
    alt Committed duplicate
        H-->>R: Stored answer with original IDs
        R-->>C: Original answer envelope
    else New turn
        S->>H: Stage and publish question and RUNNING trace
        R->>A: Question and at most four completed pairs
        alt Agent returns
            A-->>R: Answer or failure
            R->>S: Finish turn
            S->>K: Reverify caller and current graph access
            S->>H: Stage and publish terminal state and answer
            R-->>C: Answer after publication
        else Caller disconnects before finish
            R->>S: Drain writes and cancel turn
            S->>H: Publish CANCELLED when the turn is still active
        end
    end
```

Existing conversations require an active owner binding and the same graph incarnation. An explicit new request derives the conversation and question IDs from the scoped begin operation. The WebSocket sends the prospective UUID in the existing handshake envelope. The first valid turn publishes that conversation. REST and WebSocket use the same context source and linkage, with incomplete, failed and cancelled turns excluded from agent context. Every turn rereads persisted context so a reconnect receives the same history as a continuous session.

One backend process holds the Phase 4 deployment fence, and one coordinator serializes storage access. The coordinator releases its lock for model execution. An active-turn claim prevents a second agent call for the same conversation. A conflicting request returns HTTP `409` or a WebSocket error message. A deletion clears the active turn and prevents a late response from publishing. A committed duplicate returns the original answer. If a recovered begin had published a question but agent execution never produced a committed answer, a later authorized request cancels that orphan. Use a fresh request ID to retry generation.

## Client behavior

- `GET /ui/{graph}/query` keeps the JSON-encoded message response and honors `include_fields`. `/ui/{graph}/chat` keeps the authorization and conversation frames, plain-text questions, progress messages and final answer envelopes.
- HTTP chat, feedback and deletion accept an optional UUID in `Idempotency-Key`. For WebSocket clients that need retry control, select `request_ids=true` and send `{"message":"…","request_id":"<uuid>"}`. A new socket can set `first_request_id=<uuid>` to bind its first turn to a stable key. With plain frames the server assigns keys, so a client resend after a disconnect may create a new turn.
- `GET /ui/user/{user_id}` and `GET /ui/conversation/{id}` return complete arrays by advancing the existing keyset reads under the coordinator. The server returns `413` for arrays exceeding 10,000 rows or 24 MiB. Request `limit=1..100` and follow `X-History-Next-Cursor` with `cursor` for bounded arrays. Message pages start at the newest window, and each array is in chronological order. Pagination across separate requests is a live view.
- `POST /ui/feedback` accepts votes only for stored assistant messages owned by the verified caller. `GET /ui/get_feedback` keeps the array format and reports the caller's authorized histories, including for administrators. `DELETE /ui/conversation/{id}` soft-deletes only an owned conversation.
- Phase 5 stores trace lifecycle, timestamps, terminal reason codes and message links. The message sources field retains bounded display data for graph or table results. Agent steps, prompts, intermediate retrieval and raw failures stay outside that payload. `GET /ui/trace/{message_id}` returns `404` in TigerGraph mode. Legacy file traces continue through their existing path.
- Invalid or out-of-scope conversation requests return authorization or request errors. A transport or recovery failure returns `503`. Every request stays on its selected backend.

## Rebuild and restart

```powershell
python -u tests/history/chat/run_validation.py --build-only
python -u tests/history/chat/run_validation.py
```

The [launcher](run_validation.py) packages current application and frontend source, including uncommitted Phase 5 files, and uses the previously built fork images for their dependency layers after checking the dependency inputs. Each new tag includes Git HEAD and the source snapshot digest. Private runtime files are mounted separately. The test runs the backend by image ID on `tg-phase2b-routed` with no published ports. It uses a disposable TLS proxy, a temporary fence volume, and a fresh Go service with a temporary SQLite file. It removes its containers and disposable volume after the test. Synthetic history remains on the private TigerGraph test instance.

For an isolated persistent development deployment, use the resulting backend image and the [Phase 4 configuration](../service/compose.history.example.yaml). Set the application's knowledge hostname and GSQL port to match `HISTORY_KNOWLEDGE_URL` and configure the SDK to trust that HTTPS authority. Mount the protected history credential, trust roots, digest key and identity registry in the backend only. Keep the same registry, digest key and fence volume across restarts so scopes and idempotency remain stable. Stop the previous writer before starting its replacement, and follow the [Phase 4 drain and recovery procedure](../service/README.md#writer-fencing-and-recovery) after an unclean exit.

## Validation and limitations

[Recorded results](results.json) come from the [route probe](route_probe.py) on the fork-built image. The probe uses Uvicorn over real HTTP and WebSocket connections, two synthetic TigerGraph logins and the actual installed read and write protocol. A deterministic agent fixture makes context recall and failure reproducible, including returning a synthetic diagnostic that must be removed from the public message. The agent fixture leaves live model inference and knowledge retrieval outside this validation.

The rebuilt frontend passed TypeScript and Vite compilation. Vite reported a CSS minification syntax warning and a large bundle warning.

| Check | Observed result |
| --- | --- |
| Login, graph access and history | Both TigerGraph users logged in with graph-scoped permissions. HTTP and WebSocket created separate conversations, recalled the correct owner's earlier message, and returned ordered user and assistant messages from TigerGraph. Reloading history and requesting cursor pages preserved the expected sequence. A tampered cursor was rejected. |
| Owner and graph isolation | Cross-user history, chat, feedback and deletion requests were denied. Wrong-graph and missing conversation IDs were rejected before the agent ran. |
| Terminal state and replay | Duplicate first turns returned the same answer without agent execution. Conflicting retries and overlapping turns returned conflicts. Feedback replay succeeded. Agent failure, disconnect and deletion stored the expected terminal trace states. A late finish after deletion returned no answer. |
| Recovery and restart | The probe discarded the response after successful publication. The route returned `503` and further reads were blocked. After confirming the previous writer had exited and its requests were drained, the replacement recovered the journal. It read the same message IDs, preserved ownership, cancelled the orphan on retry, and recalled the prior successful context. |
| Legacy regression and storage selection | The legacy scenario completed WebSocket and HTTP turns through the disposable Go service, read six persisted messages and generated legacy trace files. That scenario changed the SQLite file hash. The same file's hash stayed identical throughout the TigerGraph scenarios. The original and Phase 1.5 backend, history and knowledge containers retained their container IDs and start times. |

TigerGraph 4.2.2 returned a neighboring double for a sub-millisecond duration in an early run. Exact equality had left that operation in `WRITING`. The corrected readback recovered the operation on startup and the suite reran against the private instance. The legacy graph listing also required global `READ_SCHEMA` on this instance. The TigerGraph chat profile uses per-graph access verification for login and graph listing, which allowed the two graph-scoped fixtures to log in without changing their grants.

Phase 5 retains the single-writer deployment and operator-managed account and graph generations. The browser uses the array API and has no cursor UI for histories above the array limit. An agent already running a blocking provider call may continue until the call returns after a disconnect or deletion. Its late results cannot publish into a deleted conversation. Legacy data migration and full trace retrieval remain outside Phase 5.
