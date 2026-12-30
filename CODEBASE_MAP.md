# GraphRAG codebase map | Phase 1

**Scope** · GraphRAG 2.0.4 · commit `b4bda957a812c1f27db0711c42328697fbef729c` · `feature/tigergraph-chat-history`

**The most important boundary is the handoff from authenticated chat to stored history.** FastAPI verifies a TigerGraph login, then forwards a Basic header to a Go service that accepts the username for ordinary history operations. The chat engine receives text pairs prepared in Python. A separate Python path saves traces to disk. Moving only the SQLite tables would leave trace access, identity resolution and agent context outside the new persistence boundary.

This is a read-only source review. The diagrams show current behavior. “Change” describes requirements for later work and flags proposal choices that still need confirmation. No service was started, no tests or database commands were run and no implementation was changed in Phase 1.

**Evidence** · [Assignment, tasks 1–3](Assignment_resources/Assignment_context.txt) · [Proposed design v0.1, sections 1–7](Assignment_resources/GraphRAG_Enhancement_Design_Proposal.docx) · [Phase 0 report](tests/history/baseline/README.md) · [Release](VERSION)

Phase 0 used the sibling deployment at the same source revision. On an empty `PhaseZeroBaseline` graph, the operator observed recall after a refresh, exported a trace and confirmed a 32 KiB SQLite file and four server JSON files. The exported turn took 2.278 s and used 1,999 tokens. Its 2 ms “Lookup History” step operated on context already supplied to the agent. It cannot measure database read latency. The evidence does not establish cross-user isolation, restart durability, populated-graph retrieval or which server UUID produced that export.

## Reading guide

| Assignment concern | Start here | Follow through |
| --- | --- | --- |
| Persist chat and traces | [Go database](chat-history/db/db.go#L33), [record types](chat-history/structs/structs.go#L12) | [UI chat and storage helpers](graphrag/app/routers/ui.py#L2937), [trace writer](graphrag/app/routers/ui.py#L105), [viewer](graphrag-ui/src/pages/TraceLogs.tsx#L138) |
| Isolate users | [Login](graphrag-ui/src/components/Login.tsx#L45), [identity resolution](graphrag/app/routers/ui.py#L253) | [Go handlers](chat-history/routes/routes.go#L173), [trace gate](graphrag/app/routers/ui.py#L817), [side menu](graphrag-ui/src/components/SideMenu.tsx#L127) |
| Restrict agent access | [Agent factory](graphrag/app/agent/agent.py#L280), [stateless API](graphrag/app/routers/inquiryai.py#L178) | [Tool catalog](graphrag/app/tools/tool_registry.py#L144), [connections](common/db/connections.py#L52), [query proxy](common/metrics/tg_proxy.py#L15) |

The final two sections distinguish [test coverage](#10-tests-and-evidence-gaps) from [proposal decisions](#proposal-reconciliation-and-decisions). Source references use the pinned checkout's line numbers. The reference files and Phase 0 report are local workspace inputs.

## Current system

```mermaid
flowchart LR
    B[React browser] -->|HTTP and WebSocket| N[nginx]
    N -->|UI assets| U[React static server 3000]
    N -->|UI API| A[FastAPI 8000]
    A -->|Login, roles, schema| T[(TigerGraph 14240)]
    A -->|History and feedback HTTP| H[Go service 8002]
    H -->|GORM| S[(SQLite chats.db)]
    H -->|Feedback role lookup| T
    A -->|Trace write and read| F[Local trace JSON files]
    A -->|Question and recent pairs| E[Classic or Agentic]
    E -->|Knowledge queries| T
    E --> L[Model provider]
    E --> M[Optional MCP servers]
    A -->|Ingest and rebuild| C[ECC 8001]
    C --> T
```

The deployment is defined in [docker-compose.yml:1–80](docker-compose.yml#L1-L80), [nginx.conf:1–47](docs/tutorials/configs/nginx.conf#L1-L47), [main.py:92–111](graphrag/app/main.py#L92-L111), [main.go:12–51](chat-history/main.go#L12-L51). The diagram follows the UI path. Direct API clients can reach additional routes outside nginx's `/ui/` mapping. Ports are the container ports. The Phase 0 deployment bound published ports to loopback.

## 1. Go history service and SQLite schema

[chat-history/main.go](chat-history/main.go#L12) `main` reads `CONFIG_FILES`, calls [config.go:28–48](chat-history/config/config.go#L28-L48) `LoadConfig`, then [db.go:24–52](chat-history/db/db.go#L24-L52) `InitDB`. It opens SQLite with a GORM logger, runs `AutoMigrate` and optionally calls `populateDB` in development. The HTTP mux exposes health, list, detail, mutation, deletion and feedback. Only logging middleware is wired. [The Dockerfile](chat-history/Dockerfile) sets the runtime directory to `/app`, so the tutorial's relative `chats.db` resolves to `/app/chats.db`.

**Existing model** from [structs.go:12–57](chat-history/structs/structs.go#L12-L57). These are GORM field and JSON mappings inferred from source. No live schema dump was taken.

| Record | Fields and constraints |
| --- | --- |
| Both tables | Embedded `Model` has a numeric `ID` primary key, `CreatedAt`, `UpdatedAt` and indexed nullable `gorm.DeletedAt`. JSON names are `id`, `create_ts`, `update_ts`, `delete_ts`. |
| `conversations` | Required `user_id`, globally unique required UUID `conversation_id`, `name`. No graph name, identity realm or owner vertex. |
| `messages` | Required UUID `conversation_id`, globally unique required UUID `message_id`, nullable UUID `parent_id`, `model_name` exposed as `model`, `content`, `role`, `response_time` in seconds, `feedback` and `comment`. No owner column. |
| Relationships | The conversation UUID and parent UUID are logical references. The structs declare no foreign keys, same-conversation parent constraints or explicit indexes on owner and message conversation lookup fields. No trace table exists. |

```mermaid
erDiagram
    CONVERSATIONS ||--o{ MESSAGES : "conversation_id"
    MESSAGES o|--o{ MESSAGES : "parent_id"
    CONVERSATIONS {
        uint id PK
        uuid conversation_id UK
        string user_id
        string name
        timestamp deleted_at
    }
    MESSAGES {
        uint id PK
        uuid message_id UK
        uuid conversation_id
        uuid parent_id
        string role
        string content
        uint feedback
        timestamp deleted_at
    }
```

**Change.** Move ownership, messages, feedback and trace associations under one verified history interface. For legacy records, establish the graph association independently or quarantine the record. A username and a conversation UUID cannot identify the original graph. **Preserve** UUIDs, parent links, timestamps, legacy field names, active/deleted semantics and role/feedback values.

**Security and cost.** [db.go:19–29](chat-history/db/db.go#L19-L29) uses a process-local read/write mutex and info-level SQL logging. [middleware.go:28–58](chat-history/middleware/middleware.go#L28-L58) `FileLogger.Write` also prints its input. Treat SQL logs as sensitive. The HTTP logger uses `logs.jsonl` independently of `chat_config.logPath`. The [runtime JSON](docs/tutorials/configs/server_config.json#L12) and Go parser use `chat_config`, while the [README example](README.md#chat-history-configuration) says `chat-history`. Client routing uses `graphrag_config.chat_history_api`. Do not confuse any of these logs with execution traces.

## 2. Conversation lifecycle and feedback

The Python proxies are in [ui.py:2694–2799](graphrag/app/routers/ui.py#L2694-L2799) and [ui.py:793–814](graphrag/app/routers/ui.py#L793-L814). Go registers handlers in [main.go:29–44](chat-history/main.go#L29-L44). The paths below show both sides of the HTTP hop.

| UI request | Current path and result |
| --- | --- |
| `GET /ui/user/{user_id}` | `get_user_conversations` → `GET /user/{userId}` → [routes.go:18–34](chat-history/routes/routes.go#L18-L34) `GetUserConversations` → [db.go:54–62](chat-history/db/db.go#L54-L62) `GetUserConversations`. Returns an array of active conversations for the supplied and matched username. No server order or pagination. |
| `GET /ui/conversation/{id}` | `get_conversation_contents` → `GET /conversation/{id}` → [routes.go:38–89](chat-history/routes/routes.go#L38-L89) `GetConversation` → [db.go:64–79](chat-history/db/db.go#L64-L79) `GetUserConversationById`. Loads the owner's conversations, finds a matching ID, then fetches messages. A missing or foreign ID yields an empty array. Go alone accepts `merge=true` to follow the most recently updated message's parent chain and sort by numeric ID. The UI proxy omits the option. |
| First write or append | `write_message_to_history` → `POST /conversation` → [routes.go:94–144](chat-history/routes/routes.go#L94-L144) `UpdateConversation`. The handler scans the user's list. No match calls [db.go:81–96](chat-history/db/db.go#L81-L96) `NewConversation` with a blank name and the incoming conversation UUID. It inserts the conversation and first message separately. A match calls [db.go:98–132](chat-history/db/db.go#L98-L132) `UpdateConversationById`. A new message ID inserts a row. An existing pair updates only feedback and comment. The response is conversation metadata. |
| `POST /ui/feedback` | `add_feedback` forwards a full Python `Message` to that same Go upsert. Returns `message` and `message_id`. Missing targets may enter the create path. There is no feedback-only existence check. |
| `GET /ui/get_feedback` | `get_conversation_feedback` → `GET /get_feedback` → [routes.go:265–333](chat-history/routes/routes.go#L265-L333) `GetFeedback`. Returns message records, including content and messages without votes. Scope depends on the role check in section 6. |
| `DELETE /ui/conversation/{id}` | `delete_conversation` → [routes.go:148–170](chat-history/routes/routes.go#L148-L170) `DeleteConversation` → [db.go:136–159](chat-history/db/db.go#L136-L159) `DeleteUserConversation`. Looks up owner and ID, then deletes messages and conversation in one transaction. GORM's embedded deletion field makes these soft deletes. Missing or foreign returns 404. Success returns 200 and a message. No trace cleanup runs here. |

**Change.** Distinguish new, resume, append and feedback. Require active ownership and graph access before dispatch. Only new chat may allocate a conversation. Require valid same-conversation parents and an existing eligible feedback target. Invalidate trace reads on deletion. **Preserve** title fallback, per-conversation deletion, branch identifiers and response contracts except documented authorization changes.

**Security and cost.** A foreign UUID absent from the caller's list can reach creation, where the existing global UUID constraint can reject it. That is not an authorized append. A soft-deleted UUID can still occupy its unique key. Ownership checks and writes use separate lock windows. There is no cross-operation transaction on first insert, no branch cycle guard in `mergeConversationHistory` and no explicit conversation activity timestamp update on append. Bound pages and use owner-scoped lookups. Distinguish no results from database errors, since some `Find` results currently go unchecked.

## 3. User and assistant message persistence

The two stateful entry points are [ui.py:3070–3149](graphrag/app/routers/ui.py#L3070-L3149) `graph_query` and [ui.py:3151–3329](graphrag/app/routers/ui.py#L3151-L3329) `chat`. Both use [schemas.py:368–395](common/py_schemas/schemas.py#L368-L395) `Message` and `Role`. The assistant's stored role is **`system`**. A progress frame is never a persisted answer.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as FastAPI UI router
    participant T as TigerGraph
    participant H as Go and SQLite
    participant E as Agent
    participant F as Trace directory
    C->>A: HTTP query or WS auth then conversation ID
    A->>T: Authenticate and resolve graph connection
    opt Resuming a conversation
        A->>H: Fetch messages with Basic identity
        H-->>A: Message array
        A->>A: Pair user messages with system replies
    end
    opt WebSocket
        A-->>C: Conversation ID
        C->>A: Question text
    end
    A->>H: POST user message
    A->>E: Question and last four pairs
    opt WebSocket progress
        E-->>A: Progress events
        A-->>C: Progress frames
    end
    E-->>A: Answer or handled failure
    A->>H: POST system message with user parent
    A->>F: Save trace keyed by system message ID
    A-->>C: Final message
    opt Same WebSocket
        A->>A: Append pair to socket memory for next question
    end
```

- **HTTP.** `GET /ui/{graphname}/query` accepts `q`, `mode`, `rag_pattern`, `conversation_id` and `include_fields`. Missing, empty or `new` generates a UUID. A supplied existing string is reused. Every HTTP turn starts with a null user parent. [ui.py:3053–3068](graphrag/app/routers/ui.py#L3053-L3068) `_select_message_fields` clears `query_sources` unless requested or `all`. The handler returns `model_dump_json()` as a string. Preserve the existing wire encoding until client tests confirm a change. Query text in a URL warrants care in access logs.
- **WebSocket.** The path is `/ui/{graphname}/chat`. Mode and pattern are URL parameters. The first frame is the full authorization value, the second is `new` or the conversation ID. The server can send a vector availability notice, a conversation ID and a downgrade note. It builds one agent per socket. Each subsequent user message points to the preceding system message on that socket. Reconnecting resets `prev_id` even on resume. Each answer points to its user message. The loop retains prior pairs locally.
- **Shared helpers.** [ui.py:2937–3007](graphrag/app/routers/ui.py#L2937-L3007) `load_conversation_history` skips missing or `new`, fetches all messages, scans for the first matching system child per user, omits unmatched turns and returns pairs with response timestamps. `run_agent` passes the last four pairs to the engine via an async worker. `write_message_to_history` posts each `model_dump()` independently. Python's `answered_question`, `response_type` and `query_sources` have no corresponding Go message fields. A live answer is richer than a stored row.

**Change.** Verify scope before reading or accepting a turn, preserve stable ordering across reconnects, make retries idempotent and surface unsaved turns. Couple final answer and trace completion with explicit failure/cancellation handling. **Preserve** both entry points, user/system roles, UUIDs, optional fields, parent semantics, timing in seconds and progress ordering. Decide how to handle multiple roots before changing existing branch behavior.

**Security and cost.** Failed history loads become empty context and failed writes are caught. A missing history URL also skips helper persistence. Proxy routes directly index that setting. A successful answer cannot certify storage. Fresh HTTP clients for individual reads and writes also add connection overhead. Current pairing is worst-case quadratic in messages after an unbounded read, followed by a four-turn slice. A bounded read with indexed parent matching would avoid that work. Limit socket memory and recheck access after deletion or permission changes.

## 4. Execution traces

1. **Collect.** [agent.py:92–264](graphrag/app/agent/agent.py#L92-L264) `TigerGraphAgent.question_for_agent` records Classic node inputs, outputs, durations and usage. [agentic_agent.py:145–285](graphrag/app/agent/agentic_agent.py#L145-L285) `AgenticAgent.question_for_agent` handles triage or aggregates usage and orchestration steps. [agentic_executor.py:36–120](graphrag/app/agent/agentic_executor.py#L36-L120) `fit_for_trace` limits selected fields using a 12,000-character serialized JSON target. Some keys, including query text, are exempt from string clipping. This is not a bound on the entire file.
2. **Handle failures.** [ui.py:2842–2935](graphrag/app/routers/ui.py#L2842-L2935) `run_agent` converts handled failures to response objects. Ordinary exceptions can carry partial steps and private `_error` from [schemas.py:68–76](common/py_schemas/schemas.py#L68-L76) `GraphRAGResponse`. Schema mapping failures have a separate no-answer path. `_agent_error_text` normally gives a generic answer or admin reference, with a distinct raw-text branch for missing resources. Failures before agent execution and cancellations need separate accounting.
3. **Write.** Both [HTTP](graphrag/app/routers/ui.py#L3139) and [WebSocket](graphrag/app/routers/ui.py#L3305) await `asyncio.to_thread(_save_trace_log, ...)` after attempting the system write. [ui.py:88–159](graphrag/app/routers/ui.py#L88-L159) validates the message key and owner, checks path containment, runs `_cleanup_old_traces`, removes `result.final_retrieval` from a copy of sources and adds an error step when applicable. It directly writes `TRACE_LOGS_DIR/<system_message_id>.json`. Fields include message and conversation IDs, username, question, answer, response time, response type, answered flag, query sources, error and timestamp. There is no durable start record or separate request-to-trace key.
4. **Read.** [ui.py:816–864](graphrag/app/routers/ui.py#L816-L864) `get_trace_log` requires authenticated UI credentials and global `superuser`, validates the key, reads the file, resolves the caller and compares the stored owner. Missing, unreadable, ownerless or mismatched records return 404. Invalid ID format returns 400 and insufficient role returns 403. It does not check whether the conversation is still active.
5. **Display.** [TraceLogs.tsx:138–259](graphrag-ui/src/pages/TraceLogs.tsx#L138-L259) `buildTraceFromMessage` transforms the server object into steps, timing, token totals and a timestamp-based session label. [TraceLogs.tsx:798–864](graphrag-ui/src/pages/TraceLogs.tsx#L798-L864) fetches by message ID, can fall back to navigation state and exports the transformed object. Its `completed` label is assigned by the client. The export is neither a raw file copy nor proof that all storage writes succeeded.

**Change.** Link trace ownership, lifecycle, deletion and retention to the conversation. Record bounded, sanitized success, failure and cancellation data. Redact inputs, outputs, earlier turns, errors and provider data before storage or client exposure. **Preserve** the owner-plus-superuser decision, answer-ID lookup, step order, timing units, usage, useful error references and UI fields.

**Security and cost.** `query_sources` can reach ordinary answer clients outside the gated trace route. Removing one retrieval field leaves nested content. Cleanup scans the directory during each save and removes JSON files by modification time after 30 days. Cleanup is opportunistic, storage is local to each container, and save exceptions are logged and swallowed. Replace per-save scans with bounded retention work. Avoid one database write per step.

## 5. Authentication and identity propagation

```mermaid
flowchart TD
    R[UI HTTP request] --> D[ui_creds and ui_basic_auth]
    W[WebSocket authorization frame] --> V[ws_basic_auth]
    D --> P[_parse_auth_header]
    V --> P
    P --> A[auth via TigerGraph listGraphs]
    A --> I[Resolve effective user and roles via SHOW USER]
    I --> G[History Basic header with resolved username or fallback]
    I --> S[WebSocket trace owner with fallback]
    A --> H[HTTP query trace uses credential username]
    I --> O[Trace reader checks role and effective owner]
    X[Non-UI HTTP request] --> Y[auth_middleware]
    Y --> Z[Request connection and route-specific checks]
```

- [Login.tsx:45–100](graphrag-ui/src/components/Login.tsx#L45-L100) `loginAction` sends password or secret via Basic and API token via Bearer. [ui.py:426–475](graphrag/app/routers/ui.py#L426-L475) `_parse_auth_header` rejects malformed values and represents a token internally with a sentinel username. [ui.py:511–641](graphrag/app/routers/ui.py#L511-L641) `auth`, `ws_basic_auth`, `ui_creds`, `ui_basic_auth` and `login` separate parsing from TigerGraph graph enumeration. Login returns `graphs`, `roles`, `graph_roles` and `username`. `ui_creds` alone only parses credentials.
- [ui.py:177–340](graphrag/app/routers/ui.py#L177-L340) `_parse_user_roles_detail` reads the current-user marker from `SHOW USER`. `_get_user_role_details` caches by input username and full credential digest for **one hour**, retrying once on an exception. Missing resolution can fall back to the input username. `_require_roles` rejects role lookup errors. [ui.py:477–494](graphrag/app/routers/ui.py#L477-L494) `_chat_history_auth_header` rebuilds Basic with the resolved name or fallback and the original credential material. Treat the service URL and transport as sensitive.
- [ui.py:3071–3090](graphrag/app/routers/ui.py#L3071-L3090) `graph_query` receives `(graphs, credentials)` but passes the graph list to `_is_superadmin`. That affects error presentation. Its trace writer uses `creds.username`. [ui.py:3170–3222](graphrag/app/routers/ui.py#L3170-L3222) `chat` obtains actual global roles and uses `ws_username` when available. A token or secret can therefore produce different trace owners across entry points. Never treat a shared sentinel as a person.
- [main.py:134–214](graphrag/app/main.py#L134-L214) `log_requests` records HTTP audit metadata with a generated request ID. `auth_middleware` bypasses the UI prefix, constructs `request.state.conn` for other authenticated HTTP requests and leaves further validation to route and SDK behavior. A socket has its own handshake with a ten-second timeout for the initial credentials frame. Its loop does not explicitly refresh the handshake identity per turn. No HTTP audit record alone proves the owner of a conversation.

**Change.** Resolve one verified principal and graph entitlement before every protected action. Fail closed on ambiguous identity, revalidate long-lived sessions and separate history credentials from caller credentials. **Preserve** supported login methods, login response shape, expiry behavior visible to clients and independent knowledge graph permissions. Bound role-cache growth and revocation delay. Avoid synchronous role lookups on the event loop and never log authentication headers.

## 6. Authorization by operation

The following are code paths and expected handler behavior. No live authorization probes were performed.

| Operation | Actual control | What the assignment requires |
| --- | --- | --- |
| List | [routes.go:173–184](chat-history/routes/routes.go#L173-L184) `auth` accepts a parsed Basic username without checking the password. Missing Basic returns 401 and a different nonempty path username returns 403. FastAPI authenticates first but forwards the supplied path name. | Derive owner from the verified principal. Treat a path username as a consistency check. Remove direct access to the legacy trust boundary at cutover. |
| Read and resume | Go checks membership in the caller's active list. Missing, foreign and some failed reads can look empty. The UI loaders do not forward a graph filter. History can be resumed without a stored association to the currently selected graph. | Check owner, current graph entitlement and active state before returning content or passing context to any engine. Define uniform missing/foreign behavior. |
| Append and feedback | An owner-list match selects update. Otherwise creation is attempted. The helper updating a message takes no owner argument. Parent ownership and relationship are not validated there. | Bind each mutation to the authorized conversation and target message. Reject unknown, deleted or mismatched references without creating rows. |
| Delete | Owner plus ID checked before transactional soft deletion. Trace files and an already-open socket's in-memory context are independent. | Keep denial indistinguishable from absence. Block subsequent reads and writes, including on an existing socket. Coordinate delete versus in-flight completion. |
| Feedback report | [routes.go:187–333](chat-history/routes/routes.go#L187-L333) `executeGSQL`, `parseUserRoles`, `hasAdminAccess`, `GetFeedback` use Basic and textual `SHOW USER` output. The [tutorial roles](docs/tutorials/configs/server_config.json#L46-L49) are `superuser` and `globaldesigner`. Configured roles can receive **all messages** via `GetAllMessages`. Other callers get their message sets. The helper has no explicit HTTP timeout or response-status check. | Adopt owner-only reporting by default. An audited cross-owner report requires a separate policy decision. Avoid forwarding content when only metrics are required. |
| Trace | Superuser plus owner, independent of the Go record. Source details may also appear in live answers. | Preserve both gates on protected traces, check the linked conversation and separate safe answer metadata from private trace detail. |

**Compatibility and cost.** Go status codes do not always survive the Python proxy. `delete_conversation` and `get_conversation_feedback` translate HTTP errors explicitly. List, detail and `add_feedback` rethrow exceptions. Document and test public outcomes before changing them. The non-admin report repeatedly loads the entire owner list inside a per-conversation loop. Use bounded, projected reads and enforce access in the data operation, independent of UI controls.

## 7. How agents receive history

```mermaid
flowchart TD
    U[UI query or chat] --> H[Load current conversation and pair messages]
    H --> P[Last four pairs]
    N[Non-UI query_with_history] --> Q[Last three caller-supplied pairs]
    P --> A[Selected agent receives context]
    Q --> A
    A --> C[Classic LangGraph]
    A --> T[Agentic triage]
    T -->|Direct answer| R[Response]
    T -->|Needs work| D[GraphRAGToolContext]
    D --> L[Planned execution]
    D --> V[Reactive loop]
    L --> K[Built-in tools or external MCP]
    V --> K
    D -->|Unsupported tool calling| C
    C -->|History route| B[Use supplied pairs and optionally merge KG results]
    B --> R
    C -->|Other routes| R
    K --> R
```

**Dispatch.** [ui.py:3012–3051](graphrag/app/routers/ui.py#L3012-L3051) `_chat_agent` normalizes mode and selection. [agent.py:280–343](graphrag/app/agent/agent.py#L280-L343) `make_agent` gets model and embedding resources and consults [capabilities.py:283–356](common/llm_services/capabilities.py#L283-L356) `supports_tool_calling`. The [socket progress helper](graphrag/app/routers/ui.py#L2801) drains events until the agent signals completion. The requested mode alone does not establish the engine that ran.

- **Classic.** [agent.py:92–132](graphrag/app/agent/agent.py#L92-L132) `TigerGraphAgent.question_for_agent` feeds the conversation into LangGraph. [agent_graph.py:162–201](graphrag/app/agent/agent_graph.py#L162-L201) `route_question` selects history, structured, vector or other paths. [agent_graph.py:250–301](graphrag/app/agent/agent_graph.py#L250-L301) `lookup_history` uses supplied state. With SupportAI enabled it contextualizes a query and [agent_graph.py:1077–1114](graphrag/app/agent/agent_graph.py#L1077-L1114) routes through search and `merge_history_context` before `generate_answer`. Otherwise it uses the pairs directly. This node performs no account-wide history read. The Phase 0 “Entry → Lookup History → Generate Answer” trace matches this Classic path.
- **Agentic.** [agentic_agent.py:70–97](graphrag/app/agent/agentic_agent.py#L70-L97) `_triage_question` can answer before schema reads or tool discovery. [agentic_agent.py:183–264](graphrag/app/agent/agentic_agent.py#L183-L264) creates `GraphRAGToolContext`, selects style and can fall back to Classic on unsupported tool calling. [conversation_window.py:24–55](graphrag/app/agent/conversation_window.py#L24-L55) `recent_turns` and `recent_conversation` select recent JSON within a 4,000-character target. An oversized newest response is trimmed while its question is kept. This is not a hard token limit.
- **Planned.** [agentic_planner.py:219–256](graphrag/app/agent/agentic_planner.py#L219-L256) `context_sections` and `plan_question` include recent pairs. [agentic_graph.py:183–310](graphrag/app/agent/agentic_graph.py#L183-L310) `run_agentic` handles context reuse, replanning, retrieval and synthesis. [agentic_executor.py:191–262](graphrag/app/agent/agentic_executor.py#L191-L262) `_run_step` and `execute_plan` process dependencies in passes. [agentic_synthesizer.py:119–146](graphrag/app/agent/agentic_synthesizer.py#L119-L146) `with_conversation` and `synthesize` assemble answer context.
- **Reactive and MCP.** [agentic_react.py:61–108](graphrag/app/agent/agentic_react.py#L61-L108) `run_react` iterates tool calls with recent context. [tool_registry.py:144–198](graphrag/app/tools/tool_registry.py#L144-L198) and [tool_registry.py:260](graphrag/app/tools/tool_registry.py#L260) `run` combine six built-ins with external tools. None of the built-ins lists stored conversations. [registry_adapter.py:46–70](graphrag/app/mcp_addons/registry_adapter.py#L46-L70) `_make_dispatcher` passes optional user metadata. [client_manager.py:154–211](graphrag/app/mcp_addons/client_manager.py#L154-L211) `call_tool` forwards it only if configured, and `get_manager` caches by graph. A connection username or tool argument is insufficient evidence of ownership.
- **Separate public API.** [inquiryai.py:117–140](graphrag/app/routers/inquiryai.py#L117-L140) `POST /{graphname}/query` calls `retrieve_answer` without stored context. [inquiryai.py:174–213](graphrag/app/routers/inquiryai.py#L174-L213) `POST /{graphname}/query_with_history` calls `retrieve_answer_with_chathistory` with at most three caller-supplied [schemas.py:23–42](common/py_schemas/schemas.py#L23-L42) `ConversationTurn` pairs. Neither path uses the UI history writer or file-trace hook. Treat submitted history as untrusted prompt input.

**Change.** Authorize and bound context before any triage, prompt, planner, retriever, fallback or MCP call. If the proposed own-history tools are approved, bind their scope on the server, cap records and tokens and return only safe fields. Asking for “all history” must never widen the owner or graph scope. The assignment requires isolation. It does not mandate a new listing tool. **Preserve** stateless client-supplied history, engine selection, fallback, legitimate KG retrieval, citations and progress. Never mix histories in graph-wide caches or give the model history credentials.

## 8. TigerGraph connections and query execution

| Path | Source and execution | Implication for history |
| --- | --- | --- |
| Connection construction | [connections.py:37–123](common/db/connections.py#L37-L123) `get_db_connection_id_token` checks `USE GRAPH`. The async verification helper releases its session. [connections.py:125–186](common/db/connections.py#L125-L186) `get_db_connection_pwd`, `get_db_connection_pwd_manual` and `elevate_db_connection_to_token` build pyTigerGraph clients with configured endpoints and limits. The password path can be lazy. UI Bearer handling separately builds a token proxy in `ws_basic_auth`. | Verify both caller identity and the named graph before using service credentials. Graph enumeration alone does not prove target-specific authorization. [inquiryai.py:47–81](graphrag/app/routers/inquiryai.py#L47-L81) `_require_graph_access` forces a schema read for `retrieve_docs`. It is used by [retrieve_docs](graphrag/app/routers/inquiryai.py#L548-L566), not automatically by every route. |
| Installed queries | [tg_proxy.py:15–114](common/metrics/tg_proxy.py#L15-L114) `TigerGraphConnectionProxy.__getattr__` intercepts `runInstalledQuery`. `_runInstalledQuery` submits asynchronously with thread and memory limits, polls status synchronously, retries result retrieval and emits metrics. [HybridRetriever.py:15–82](graphrag/app/supportai/retrievers/HybridRetriever.py#L15-L82) `HybridRetriever.search` shows named calls with parameters. | Reuse the named-query pattern and telemetry. A 0.5 s polling sleep can exceed the proposal's page latency budget. The loop tests result truthiness, so empty responses and a missing overall deadline deserve explicit tests. Measure before choosing a client path. |
| Setup versus runtime | [retriever_render.py:125–192](common/db/retriever_render.py#L125-L192) `install_retrievers` builds and submits installation blocks through `conn.gsql`. [supportai.py:67–139](graphrag/app/routers/supportai.py#L67-L139) exposes initialization, ingestion and search. [graph_rag.py:126–203](ecc/app/graphrag/graph_rag.py#L126-L203) `stream_docs` and `stream_chunks` use async queries. | Keep setup privileges separate from normal chat. Exclude internal history from graph menus, initialization, ingestion, rebuild, registration and search. Preserve ECC's document pipeline. |
| Structured retrieval | [graphrag_tools.py:150–222](graphrag/app/tools/graphrag_tools.py#L150-L222) `structural_retrieve` maps schema, tries [generate_function.py:109–135](graphrag/app/tools/generate_function.py#L109-L135) `GenerateFunction._run` and can fall back to Cypher. It retrieves candidate function descriptions, validates the generated call via [validation_utils.py:82–147](graphrag/app/tools/validation_utils.py#L82-L147) `validate_function_call`, then [generate_function.py:239–268](graphrag/app/tools/generate_function.py#L239-L268) executes the parsed expression against the connection. | Never put history queries, metadata or a history-capable connection in the generated function catalog. Validation of a function name does not establish row ownership. |
| Cypher | [generate_cypher.py:50–60](graphrag/app/tools/generate_cypher.py#L50-L60) `run_cypher` uses `runInterpretedQuery`. [generate_cypher.py:102–176](graphrag/app/tools/generate_cypher.py#L102-L176) `check_cypher` rejects write clauses and tries semantic checking. `generate_and_run_cypher` can proceed when checking is unavailable. [queryai.py:22–59](graphrag/app/routers/queryai.py#L22-L59) `generate_cypher` is a separate generation route. Its call supplies just the question, while [GenerateCypher._run](graphrag/app/tools/generate_cypher.py#L270) also requires history. This apparent signature mismatch is a static observation. | Keep generated retrieval on a restricted KG connection, including for privileged callers. Read-only queries can still disclose data if granted access. Never expose a general history query interface. |
| Shared resources | [config.py:576–661](common/config.py#L576-L661) `_build_embedding_store` and `get_embedding_store` use configured credentials and support per-graph caching. `make_agent` calls the no-argument getter. Both [Classic](graphrag/app/agent/agent.py#L54) and [Agentic](graphrag/app/agent/agentic_agent.py#L121) can switch that store via [tigergraph_embedding_store.py:155–169](common/embeddings/tigergraph_embedding_store.py#L155-L169) `set_graphname`. [agentic_planner.py:96–134](graphrag/app/agent/agentic_planner.py#L96-L134) caches schema summaries by host and graph. | Review concurrent graph switches and privilege-sensitive caches. These paths are separate from the UI user's connection. Do not attach history data or identity to a shared mutable store. |

**Change.** Keep the proposed history credentials server-only and distinct from knowledge retrieval, setup and end-user sessions. Check effective permissions with the pinned TigerGraph edition before relying on isolation. Bound connection concurrency, timeouts, retries and payloads. **Preserve** supported authentication, graph selection for authorized knowledge graphs, installed retrieval queries, metrics, schema validation and legitimate fallback behavior.

## 9. Browser API compatibility

[nginx.conf:28–47](docs/tutorials/configs/nginx.conf#L28-L47) proxies chat upgrades and UI requests. [The React router](graphrag-ui/src/main.tsx#L63) also exposes `/trace/:messageId`. Browser paths below assume the default empty [config.py:371–377](common/config.py#L371-L377) `PATH_PREFIX`.

| Consumer and source | Dependency to preserve | Change and operational concern |
| --- | --- | --- |
| [Login.tsx:45–100](graphrag-ui/src/components/Login.tsx#L45-L100) `loginAction`, [useRoles.ts:42–81](graphrag-ui/src/hooks/useRoles.ts#L42-L81) `useRoles`, [Setup.tsx:1030–1055](graphrag-ui/src/pages/Setup.tsx#L1030-L1055) | `POST /ui/ui-login`, fallback `GET /ui/roles`, refresh `GET /ui/list_graphs`. Session storage holds auth, site and resolved username. | Treat client roles as presentation hints. Filter internal graphs server-side. Never add private history credentials to the browser. |
| [SideMenu.tsx:62–66](graphrag-ui/src/components/SideMenu.tsx#L62-L66) and [SideMenu.tsx:126–214](graphrag-ui/src/components/SideMenu.tsx#L126-L214) `fetchConvList`, `loadDetails`, `fetchHistory2`, `loadMore` | The list must be an array. Sort by `update_ts` or `create_ts`. Load ten full message lists per page in parallel and derive last activity from messages. | One list plus up to ten detail requests per page. A cursor envelope without a UI change would look empty. Return bounded summaries and coordinate pagination and activity order. |
| [SideMenu.tsx:400–438](graphrag-ui/src/components/SideMenu.tsx#L400-L438) `resumeConvo`, [ActionProvider.tsx:134–201](graphrag-ui/src/actions/ActionProvider.tsx#L134-L201) `ActionProvider` | Refetch detail, save `selectedConversationData`, sort by creation time, render `user` and `system`, restore answer ID and feedback. | The restored bot object carries `message_id` and `messageId` but omits `conversation_id`. Test feedback on restored turns because Python requires both IDs. Clear stale data on logout, graph or owner change. |
| [ActionProvider.tsx:36–66](graphrag-ui/src/actions/ActionProvider.tsx#L36-L66) `conversationManager`, [ActionProvider.tsx:88–125](graphrag-ui/src/actions/ActionProvider.tsx#L88-L125) and [ActionProvider.tsx:295–368](graphrag-ui/src/actions/ActionProvider.tsx#L295-L368) | Open socket after graph selection, send auth then conversation ID, process ID, notes, progress and final JSON. Stop closes the connection and updates the UI. | Keep frame order, reconnect and stop behavior. Treat client-cached IDs as references requiring reauthorization. A stopped browser request does not prove server cancellation. |
| [SideMenu.tsx:216–279](graphrag-ui/src/components/SideMenu.tsx#L216-L279) `clearOlder`, `deleteConversations`, [SideMenu.tsx:300–389](graphrag-ui/src/components/SideMenu.tsx#L300-L389) `deleteOne`, `clearAll`, `deleteSelected` | Single-ID DELETE requests in batches of five. Clear-all relies on the full list. | Most paths track successful IDs. `clearOlder` discards request failures before slicing local state. Handle partial failures and page boundaries when list semantics change. |
| [Interact.tsx:25–74](graphrag-ui/src/components/Interact.tsx#L25-L74) `Interactions.sendFeedback` | Sets the vote optimistically and posts the full message to `/ui/feedback`. Numeric values 0, 1 and 2 mean none, up and down. | Check the response and tolerate existing payloads while processing only authorized feedback fields. No direct `/ui/get_feedback` caller was located in the tracked React source. Keep the API for other clients pending review. |
| [CustomChatMessage.tsx:271–303](graphrag-ui/src/components/CustomChatMessage.tsx#L271-L303) `onViewTrace`, [TraceLogs.tsx:798–864](graphrag-ui/src/pages/TraceLogs.tsx#L798-L864) `TraceLogs` | The message toolbar probes `/ui/trace/{message_id}` and the viewer fetches it again. Keep answer-ID keys, fallback display and exportable timing and steps. | The [toolbar condition](graphrag-ui/src/components/Interact.tsx#L124) allows superuser, global designer or graph admin visibility, while the backend requires an owning superuser. Align the affordance with the stricter server rule. Avoid duplicate large reads. |
| [GraphRAGConfig.tsx:1108–1117](graphrag-ui/src/pages/setup/GraphRAGConfig.tsx#L1108-L1117) and [ui.py:4719–4747](graphrag/app/routers/ui.py#L4719-L4747) `save_graphrag_config` | Settings expose the legacy history URL. Config saves have role checks. | Coordinate removal or deprecation with cutover. The URL currently determines where Python forwards credential material. Do not expose replacement service credentials in settings. |

## 10. Tests and evidence gaps

[Go test target](chat-history/Makefile#L4) uses `go test ./...`. The [pull-request workflow](.github/workflows/pull-test-merge.yaml#L60-L67) copies Python tests into the app tree before pytest. Phase 0 ran only the three trace suites listed below for this evidence set. Other rows describe source coverage, not new pass results.

| Source and examples | Existing signal | What remains to demonstrate |
| --- | --- | --- |
| [config_test.go:9](chat-history/config/config_test.go#L9) `TestLoadConfig`, [structs_test.go:7](chat-history/structs/structs_test.go#L7) `TestRole`, `TestFeedback` | Config decoding and enum compatibility. | Preserve field and role representations through migration and UI reload. |
| [db_test.go:23–134](chat-history/db/db_test.go#L23-L134) `TestInitDB`, `TestGetUserConversationById`, `TestUpdateUserConversationById`, [db_test.go:134](chat-history/db/db_test.go#L134) `TestParallelWrites` | SQLite setup, membership, message/feedback and concurrent writes. | Race append against deletion across replicas, duplicate request IDs, stable ordering and partial-write recovery. |
| [routes_test.go:29–198](chat-history/routes/routes_test.go#L29-L198) `TestGetUserConversations_403`, `TestDeleteConversation`, [routes_test.go:220–382](chat-history/routes/routes_test.go#L220-L382) `TestMergeMessageHistory`, `TestUpdateConversation_FirstMessage`, `TestUpdateConversation_nthMessage` | Basic-header presence, path mismatch, missing/foreign deletion, branches, first and subsequent messages. | Use two verified identities through HTTP and WS for reads, resume, append, feedback, parent validation, delete and trace. Check stored state after denial. |
| [routes_test.go:475](chat-history/routes/routes_test.go#L475) `TestExecuteGSQL`, [routes_test.go:525](chat-history/routes/routes_test.go#L525) `TestParseUserRoles`, [routes_test.go:565](chat-history/routes/routes_test.go#L565) `TestGetFeedback` | Textual role parsing and feedback tests with configuration dependencies. | Decide reporting policy, exercise role loss, token/secret resolution, malformed identity and service failures. Do not carry cross-owner reporting into an owner-only policy by accident. |
| [test_query_with_history_isolation.py:14](graphrag/tests/test_query_with_history_isolation.py#L14) `TestCallerSuppliedHistory`, `TestNoProcessGlobalHistory`, [test_continuous_conversation.py:9](graphrag/tests/test_continuous_conversation.py#L9) `TestContinousConversationInquiryAI` | Caller-supplied turn limits and checks for process globals. The older continuous-conversation class is skipped. | Test stored context through fresh sessions, concurrent users, changed graph grants and expired credentials. Caller-supplied tests cannot certify storage isolation. |
| [test_chat_error_trace.py:24](graphrag/tests/test_chat_error_trace.py#L24) `TestErrorMessage`, `TestTraceLogRecordsTheError` · [test_structural_trace.py:59](graphrag/tests/test_structural_trace.py#L59) `TestStructuralRetrieveQuery`, `TestCheckBeforeRun` · [test_trace_output_note.py:27](graphrag/tests/test_trace_output_note.py#L27) `TestFitForTrace`, `TestStepTrace` | Phase 0 recorded **7 + 25 + 9 = 41 passes**. Error privacy, query attempts, trace shape and truncation notes. | Keep these expectations while replacing file-specific fixtures. Verify trace role and owner jointly, failed and interrupted turns, retention, redaction, restart and UI export. |
| [test_agentic_conversation_routing.py:23](graphrag/tests/test_agentic_conversation_routing.py#L23) `TestConversationWindow`, `TestPlanCheck`, `TestAnswerStepSeesTheConversation` · [test_context_token_limit.py:14](graphrag/tests/test_context_token_limit.py#L14) `TestFitContext` | Recency, answer reuse and context limits. | Exercise Classic, Planned, Reactive and fallback with distinct user fixtures. Check model inputs, outputs, citations, MCP calls and traces for foreign data, including an “all history” request. |
| [test_retrieve_docs_auth.py:28](graphrag/tests/test_retrieve_docs_auth.py#L28) `TestRetrieveDocsAuthenticatesTheCaller`, [test_async_id_token_connection.py:54](graphrag/tests/test_async_id_token_connection.py#L54) `TestVerifyReleasesItsSession` | Graph-scoped checks, session lifetime and denial versus outage. | Verify actual KG and history permissions, lack of access through generic routes, generated queries and shared stores, including concurrent graph selection. |

**Change.** Add contract, authorization, UI and integration evidence around the existing tests in a later phase. Keep unit tests deterministic and synthetic. Benchmark separately from model generation and measure page and write latency, throughput, contention, errors and denial counts. **Preserve** the Phase 0 result set as the comparison point for behavior. No workload benchmark or adversarial outcome can be inferred from the passing trace tests.

## Proposal reconciliation and decisions

The proposal correctly identifies the separate service, GORM, the Basic-username trust boundary, file traces and the superuser-plus-owner rule. The following differences affect the feasibility or compatibility of the proposed design.

| Proposal reference | What the repository actually does | Consequence for later review |
| --- | --- | --- |
| §§1–2, integrated Python service and dedicated graph | No shared history repository exists. Go owns conversation state, Python owns traces and other graph query routes may be stateless. | Decide the exact persistence boundary. Keep client-supplied context separate from stored user records. |
| §3, owner, graph, sequence and lifecycle fields | SQLite lacks graph association, sequence and version fields. Parent links can restart at a new root. Old traces have answer IDs but no independent turn lifecycle. | Preserve IDs. Define order, orphan handling and mapping evidence before import. Do not infer graph ownership from the active UI selection. |
| §4, verified owner and indistinguishable 404 | Current list mismatch, detail, deletion and trace outcomes differ. HTTP and WS identity resolution also differ. The feedback report can span users. | Confirm the intended error contract, reporting scope and identity mapping. Keep ordinary history owner-only even for administrators. |
| §4, read-only own-history tools | The current lookup consumes prepared pairs. The agent registry has no history listing service. The caller's graph connection and configured embedding resources can have different privileges. | Decide whether scoped tools are needed. Restrict knowledge access independently of prompts or tool selection. |
| §§3, 5, start and finish lifecycle | Current user write, system write and trace write are independent. A failure can leave partial data. Deletion leaves files behind. | Verify transaction guarantees on the actual edition before promising atomicity. Decide recovery, idempotency, trace lifetime and deletion policy together. |
| §5, pages of 25 capped at 100, 256 KiB trace limit and latency goals | Today the browser pages ten details locally, Python scans whole histories and selected trace fields have individual limits. There is no whole-record cap or representative p95 measurement. | Treat these numbers as proposals. Measure at the suggested 10k conversations, 100k messages and 20 concurrent sessions before accepting the 250 ms page and 200 ms added persistence p95 goals. |
| §6, migration and rollback | No backend switch, reconciliation or reverse export was identified. The Go service is still built and deployed. | Inventory [root Compose](docker-compose.yml#L38), [tutorial Compose](docs/tutorials/docker-compose.yml#L39), [Kubernetes](graphrag-k8s.yml#L112), [release builds](.github/workflows/onprem-build.yaml#L84), config variants and settings together. Decide snapshot, recovery and rollback responsibilities before cutover. |

**Phase 1 ends here.** This map describes what exists and where changes would be required. It creates no graph types, installed queries, credentials, application code or deployment changes.
