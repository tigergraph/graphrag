# Phase 2A | ChatHistory schema review

**Decision for approval** · Keep one dedicated `ChatHistory` graph with five graph-local vertex types. Use a **private TigerGraph instance for history** when knowledge-graph users hold global privileges, as in the local baseline. Keep the existing knowledge database untouched. The [proposed GSQL](../../../graphrag/history_schema/ChatHistory.gsql) is a fresh-install draft. No graph, job, grant or application change was applied.

[Assignment tasks 1–3](../../../Assignment_resources/Assignment_context.txt) require persistence and owner isolation through both the API and the agent. This review refines [proposal v0.1, §§2–6](../../../Assignment_resources/GraphRAG_Enhancement_Design_Proposal.docx) against the [Phase 1 findings](../../../CODEBASE_MAP.md#proposal-reconciliation-and-decisions) and [Phase 1.5 validation](../dev_stack/README.md) at fork commit `b4bda95`. Phase 1.5 verified Classic and Agentic chat, parent links, trace lookup and restart on SQLite and files with one superuser. It gives a regression baseline. Two-user isolation and graph-backed durability remain untested.

## What 4.2.2 establishes

| Evidence | Consequence |
| --- | --- |
| Read-only Docker image inspection and `gsql version` on 28 Dec 2026 | `tigergraph/community:4.2.2`, Community GSQL 4.2.2, build `b17ceb83`. |
| `gsql ls` | Only `PhaseZeroBaseline()`, no global vertex or edge types, package `gds`, syntax and JSON API v2. Adding another graph on this installation was never attempted. |
| `gadmin config get RESTPP.Factory.EnableAuth` returned **false** | RESTPP authentication is disabled. A successful UI login gives no assurance of direct database enforcement. Require [authenticated RESTPP](https://www.tigergraph.com/docs/tigergraph-server/4.2/user-access/enabling-user-authentication), private network paths and denial tests on the history target before storing user data. No setting was changed. |
| [4.2 edition matrix](https://www.tigergraph.com/docs/tigergraph-server/4.2/intro/comparison-of-editions) and [access model](https://www.tigergraph.com/docs/tigergraph-server/4.2/user-access/access-control-model) | Community lists dynamic schema change and ACID transactions, built-in roles only, single server, 300 GB combined graph/vector limit, export/import recovery and no HA replication. Do not assume custom roles, per-row enforcement or serializable read-check-write. |
| [Local change jobs](https://www.tigergraph.com/docs/gsql-ref/4.2/ddl-and-loading/modifying-a-graph-schema), [IDs and reverse edges](https://www.tigergraph.com/docs/gsql-ref/4.2/ddl-and-loading/defining-a-graph-schema) | Mirrors the fork's [empty graph](../../../graphrag/app/routers/ui.py#L886) and [job builder](../../../common/db/schema_utils.py#L1097). Local types avoid shared global schema. Reverse edges are maintained automatically. Readable IDs cost one extra stored attribute and simplify projections. Compilation and privileges still need a disposable target. |

## Relationships

```mermaid
erDiagram
    CH_User ||--o{ CH_Conversation : CH_OWNS
    CH_Conversation ||--o{ CH_Message : CH_HAS_MESSAGE
    CH_Message }o--o| CH_Message : CH_REPLIES_TO
    CH_Message |o--o| CH_Message : CH_PREVIOUS
    CH_Conversation ||--o{ CH_Trace : CH_HAS_TRACE
    CH_Trace |o--|| CH_Message : CH_FOR_QUESTION
    CH_Trace |o--o| CH_Message : CH_FOR_MESSAGE
    CH_Trace ||--o{ CH_TraceStep : CH_HAS_STEP
```

Read each row from the left vertex to the right. Counts describe valid committed data. GSQL defines types, primary identity and endpoints. The trusted writer and installed queries must enforce counts, immutability, role checks, scope and uniqueness beyond the primary ID. Write only the forward edges. No edge attributes are needed.

| Forward edge | Automatic reverse | Outgoing per source | Incoming per target |
| --- | --- | --- | --- |
| `CH_OWNS` | `CH_OWNED_BY` | 0..many conversations | Exactly 1 owner |
| `CH_HAS_MESSAGE` | `CH_IN_CONVERSATION` | 0..many messages | Exactly 1 conversation |
| `CH_REPLIES_TO` | `CH_HAS_REPLY` | 0..1 earlier parent | 0..many children, including branches |
| `CH_PREVIOUS` | `CH_NEXT` | 0..1 chronological predecessor | 0..1 successor |
| `CH_HAS_TRACE` | `CH_TRACE_OF` | 0..many traces | Exactly 1 conversation |
| `CH_FOR_QUESTION` | `CH_QUESTION_TRACE` | Exactly 1 user message | 0..1 trace per question |
| `CH_FOR_MESSAGE` | `CH_ANSWER_TRACE` | 0..1 system answer | 0..1 trace per answer |
| `CH_HAS_STEP` | `CH_STEP_OF` | 0..128 retained steps | Exactly 1 trace |

A turn is one accepted question and at most one persisted answer. Internal attempts are steps. A new generation gets a new question/turn. Imported branches can have several replies to one question. Quarantine conflicting trace associations instead of picking a winner. Missing or expired traces do not invalidate messages.

## Field contract

The GSQL is authoritative for spelling. All fields below are required unless a sentinel is given. Use canonical UUID strings for conversation, message, request and trace IDs. Only the server allocates resource IDs. Scalar references must match the typed links and their conversation. Validate both ends before writing to prevent placeholder vertices. IDs, owner, graph binding, sequence, parent and original content are immutable.

[4.2 primitive types](https://www.tigergraph.com/docs/gsql-ref/4.2/ddl-and-loading/attribute-data-types) support 64-bit `UINT` and `INT`. Use UTC Unix milliseconds for `*_ms` to preserve subsecond order, finite nonnegative `DOUBLE` seconds for durations to match Python, and `0` only for absent optional dates. Normalize API timestamps to RFC 3339 UTC. Preserve finer legacy precision in the migration manifest. Validate UTF-8 bytes before submission. The following conservative caps are proposed application limits below the [engine limits](https://www.tigergraph.com/docs/gsql-ref/4.2/tutorials/gsql-101/define-a-schema). Reject oversized messages, never silently shorten a conversation.

### CH_User and CH_Conversation

| Vertex | Fields | Meaning and constraints |
| --- | --- | --- |
| User | **`principal_key STRING`** | Opaque stable ID for a verified issuer/realm and subject, at most 256 bytes. A resolved, case-preserved TigerGraph username requires a realm and account-generation mapping to prevent name reuse. No tokens or passwords. |
| User | `created_ms UINT` | First registration time, positive and immutable. |
| Conversation | **`conversation_id STRING`** | Global within this type. An unknown supplied ID cannot create a conversation. |
| Conversation | `owner_key STRING`, `graph_key STRING`, `graph_name STRING` | Exact principal key, stable knowledge deployment plus graph incarnation (≤256 bytes), display name (≤256 bytes). A trusted registry resolves the current name. A recreated graph with the same name gets a new key. |
| Conversation | `display_title STRING`, `created_ms UINT`, `updated_ms UINT`, `deleted_ms UINT` | Title ≤512 bytes, blank allowed. Creation ≤ last activity. Delete sets both activity and deletion time. |
| Conversation | `lifecycle_state STRING`, `revision_no UINT` | `ACTIVE` or `DELETED`. Revision starts at 1 and advances on each committed change, never on replay. |
| Conversation | `last_seq UINT`, `tail_message_id STRING`, `active_trace_id STRING` | High-water sequence and newest message ID, initially 0 and empty. Empty active ID means idle. At most one live turn per conversation. |

### CH_Message

| Fields | Meaning and constraints |
| --- | --- |
| **`message_id STRING`**, `conversation_id STRING`, `parent_id STRING` | Message UUID, enclosing conversation UUID and earlier reply target. Empty parent maps to JSON null. |
| `sequence_no UINT`, `role_name STRING` | Unique positive append position within a conversation. Exact [wire roles](../../../chat-history/structs/structs.go#L44) are `user` and `system`. |
| `turn_key STRING`, `request_digest STRING`, `turn_state STRING` | Turn UUID shared by a pair. User carries a 64-hex-character keyed digest of canonical request fields and `RUNNING`, `SUCCEEDED`, `FAILED`, `CANCELLED` or `LEGACY`. System carries empty digest/state. Imported users without replay evidence use empty digest and `LEGACY`. This receipt survives trace expiry. |
| `content_text STRING`, `model_name STRING`, `created_ms UINT`, `updated_ms UINT` | Content ≤256 KiB, model ≤256 bytes or empty if unavailable. Reject empty new questions. Preserve empty fallback answers if emitted. Creation ≤ update. |
| `response_time_s DOUBLE`, `response_kind STRING`, `answer_flag INT` | System latency (0 if absent), Python `response_type` ≤64 bytes or empty, `answered_question` coded −1 unknown, 0 false, 1 true. Unknown is distinct from an unanswered question. |
| `feedback_code UINT`, `feedback_comment STRING` | 0 none, 1 up, 2 down. Comment ≤4 KiB, empty allowed. Only an existing system message can be rated. |
| `sources_json STRING` | ≤16 KiB JSON object of safe display citations, default `{}`. Exclude step data, internal queries and retrieval bodies so trace expiry actually removes diagnostics. |

**Ordering.** Allocate `last_seq + 1` under serialization. Link the new message to the old tail and advance the tail. Sort ascending by `(sequence_no, message_id)`. A system message replies to its own turn's user. A user may reference an earlier system message or start a root. Enforce same-conversation membership and strictly lower parent sequence to exclude cycles. For example, after a reconnect, message 3 can have no parent and still follow message 2. The extra chronological edge costs one edge pair per append and supports bounded backward reads across roots. Following reply links alone would lose [resumed context](../../../graphrag/app/routers/ui.py#L3244).

### CH_Trace and CH_TraceStep

| Vertex | Fields | Meaning and constraints |
| --- | --- | --- |
| Trace | **`trace_id STRING`**, `conversation_id STRING`, `request_id STRING` | Trace ID equals the turn key, scoped to one conversation. Request ID identifies the accepted attempt for retries. No user-supplied trace ID. |
| Trace | `question_message_id STRING`, `answer_message_id STRING` | Question required at begin. Answer empty until one is persisted. Both must match turn, role, parent and edges. |
| Trace | `engine_name STRING`, `trace_state STRING`, `error_code STRING` | Actual engine/path ≤64 bytes, including fallback or `unknown`. Same states as the user receipt. `LEGACY` is import-only and terminal. Allowlisted failure code ≤64 bytes or empty. A negative answer can still be a successful execution. |
| Trace | `started_ms UINT`, `finished_ms UINT`, `expires_ms UINT`, `latency_s DOUBLE` | Positive start, completion ≥ start, expiry = completion + 30 days. Finish and expiry zero while running. Latency from a monotonic timer, 0 pending. |
| Trace | `input_tokens INT`, `output_tokens INT`, `total_tokens INT` | Provider counts ≥0 or −1 unknown. Do not double-count nested calls or infer a zero bill. |
| Trace | `format_version UINT`, `metadata_json STRING` | v1. Remaining sanitized `query_sources` object ≤32 KiB, e.g. plan and aggregate usage. Default `{}`. Exclude `agent_steps`, full retrieval and text already available on messages. |
| Trace | `kept_steps UINT`, `omitted_steps UINT`, `is_truncated BOOL` | Kept count equals linked steps. Omitted counts whole steps discarded. Flag any size-based loss, including a shortened field. |
| Step | **`step_id STRING`**, `trace_id STRING`, `step_no UINT` | Key = trace UUID + slash + decimal ordinal, no leading zeros. Unique, contiguous 1-based emission order within trace. Repeated node names are valid. |
| Step | `node_name STRING`, `step_kind STRING`, `duration_s DOUBLE` | Recorded node and category ≤128 bytes each, `unknown` when absent. Finite seconds, 0 if unmeasured. Order describes observation, not causality between parallel calls. |
| Step | `input_json STRING`, `output_json STRING`, `usage_json STRING`, `is_truncated BOOL` | Sanitized JSON values, literal `null` when absent. Usage may include individual calls. Limit the serialized step to 8 KiB, flag any clipping. |

**Trace policy.** Redact before persistence, including error paths. Allowlist diagnostic fields and remove credentials, raw prompts, private reasoning, sensitive tool data and unrestricted chunks. Keep the first 128 steps at most and stop earlier at **256 KiB** for the UTF-8 JSON of the trace record plus steps, including truncation markers. Replace oversized values with valid omission markers. Preserve failure codes even if the last step is lost. This budget excludes separately stored messages and graph overhead. Budget transport escaping and response size separately. Batch the steps at finish to avoid one network call per node. A single blob would be cheaper to write but would require decoding the entire trace to select a step.

## Access boundary and turn lifecycle

```mermaid
sequenceDiagram
    participant C as HTTP or WebSocket
    participant H as Trusted history service
    participant G as Private ChatHistory
    participant A as Agent
    C->>H: Auth, graph, conversation or new, question
    H->>H: Resolve subject and check current knowledge graph access
    H->>G: Authorized begin or replay under conversation guard
    alt Missing, foreign, deleted or wrong graph
        G-->>H: No authorized match
        H-->>C: Deny before agent runs
    else Accepted new turn
        G-->>H: User and running trace committed, bounded context
        H->>A: Authorized pairs and current question
        A-->>H: Answer or failure and diagnostic events
        H->>H: Recheck access, sanitize and cap
        H->>G: Finalize matching live turn under guard
        G-->>H: Terminal outcome committed
        H-->>C: Existing answer envelope or explicit failure
    else Same request and digest
        G-->>H: Stored outcome or in progress
        H-->>C: Replay or report pending
    end
```

**Authorization.** Resolve Basic, bearer and secret credentials to a unique verified principal on HTTP and WebSocket entry, reconnect and subsequent operations. Recheck expiry, current graph grants and roles before disclosing results. Reject unresolved shared identities and sentinel usernames. The path username, message body, model and cached roles cannot select the owner. Key caches by principal, graph incarnation and conversation, invalidate on revocation or deletion.

For a list, traverse from the verified user. For a direct ID, resolve membership in the same installed query before projecting any data. Require exactly one owner edge matching both `owner_key` and the principal, an active conversation, an authorized graph key, and consistent message, trace and step links. Reject malformed paths and alert privately. Apply this predicate to context, reads, writes, feedback, deletion and exports. Invalid authentication gives 401, missing trace role gives 403 before lookup, and absent, foreign, deleted or wrong-scope IDs give the same 404. Authentication or storage outages fail closed with a retryable error. Use equivalent socket errors without revealing existence.

**Deployment.** Only a trusted backend may supply the principal to parameterized installed history queries. Separate provisioning, maintenance and runtime identities. Test the minimum built-in rights on Community. Block direct data endpoints and arbitrary queries at a private service boundary if grants are broader. An app owner check cannot constrain someone with direct database superuser access. Keep history administrators inside the trusted operator boundary. A shared [MultiGraph deployment](https://www.tigergraph.com/docs/tigergraph-server/4.2/intro/multigraph-overview) saves resources only if no untrusted global identity or generic route can reach history. A graph per knowledge graph duplicates migrations and scatters user history.

Exclude history from graph discovery, setup, ingestion, generic queries, generated GSQL/Cypher, installed-query menus, MCP and agent credentials. Even a knowledge superuser gets only their own history through the product. Classic, Planned, Reactive and fallback paths receive filtered context. Any future “all history” tool gets only a bounded authorized listing for the caller and current graph. Expose no owner argument, arbitrary query or trace access to the model.

### Write protocol and recovery

1. **Serialize mutations.** For the single-server starting point, route every mutation, including expiry and deletion, through one exclusive writer with a per-conversation queue. No second writer may take over until the first is fenced off and uncertain writes reconciled. Multiple API processes must use that writer. A replicated writer requires proven cross-process fencing or equivalent database serialization. A revision check alone cannot prevent concurrent updates. No lock spans model generation.
2. **Begin.** Allocate a new conversation UUID only for an explicit new conversation. Persist it with its first accepted question so unused sockets leave no records. Generate a request UUID once per logical turn. Derive stable turn and message UUIDs from scoped names (service namespace, principal, graph key, conversation, request, record kind). Under the guard, authorize first, then look up the derived user ID. Compare a server-keyed digest over canonical question, parent and effective options. Same input returns the saved outcome or pending status. Conflicting reuse or a different turn while busy gives 409. Persist question, `RUNNING` trace, membership, pointers and revision together.
3. **Finish.** Reacquire the guard. Check active state, current authorization, matching active trace and receipt. A competing delete wins over late completion. Append one system answer on success, or an optional safe fallback on failure. Store terminal trace and steps, update the user receipt, clear the active pointer and advance revision together. A repeated finish must match the stored outcome, never overwrite it. After trace expiry, return only the durable message outcome. Legacy clients supply no stable retry key, so independent resends, especially `new`, cannot be deduplicated reliably. Never deduplicate by question text. The guarantee covers storage retries, not exactly-once model execution.
4. **Recover.** Require one verified atomic mutation per begin or finish including all edges. After a timeout, read back IDs, counts and revision under the guard before retrying. Block an ambiguous conversation from serving partial results. A watchdog marks stale runs failed after the configured model deadline plus grace, or cancelled on confirmed cancellation. Revocation permits only trusted cleanup without answer disclosure. Socket close alone proves no cancellation. If rollback, isolation or crash tests fail, block rollout and revise the schema for staged publication and reconciliation.
5. **Manage.** Feedback sets an absolute vote/comment under the same guard. Identical replay is a no-op, conflicting legacy updates use last serialized write. Retain conversations until deletion. Tombstone first, clear the active turn, deny all descendants immediately, then purge steps, traces, messages and conversation in restartable batches. Never reuse IDs or let a stale finish recreate a missing conversation. Repeated delete leaves state unchanged. Remove an unused user only after an ownership recheck. Apply deletion to caches, snapshots and restores.
6. **Expire.** Hide terminal traces at `now >= expires_ms` even if cleanup lags. Purge their steps and traces in bounded batches, retaining the user receipt and messages. Sweep with checkpoints and monitor backlog. Benchmark this scan before relying on an expiry index. The 30-day window is a policy proposal based on [current file cleanup](../../../graphrag/app/routers/ui.py#L88). Backup retention and erasure deadlines require operator approval.

## API compatibility and cost

| Existing consumer | Proposed mapping and tradeoff |
| --- | --- |
| [List, detail, delete, report](../../../graphrag/app/routers/ui.py#L2694) and [sidebar](../../../graphrag-ui/src/components/SideMenu.tsx#L126) | Keep `/ui/user/{user_id}` and `/ui/conversation/{conversation_id}` arrays, UUIDs, `user_id`, `name`, `create_ts`, `update_ts`, null `delete_ts`, message fields and single-ID DELETE. Filter list by current grants across graphs. Resolve graphless detail from its stored binding. Resume requires an exact graph match. Legacy integer GORM `id` has no graph equivalent. Audit external consumers before dropping it or add a compatibility mapping. |
| [HTTP and socket chat](../../../graphrag/app/routers/ui.py#L3070), [message model](../../../common/py_schemas/schemas.py#L371) | Keep `GET /ui/{graphname}/query` JSON-string response and `include_fields`, socket `/ui/{graphname}/chat` auth, ID/new, progress and answer order. Preserve live response fields separately from sanitized history. Keep caller-supplied `query_with_history` and stateless query routes outside persistence. |
| [Feedback](../../../graphrag/app/routers/ui.py#L793) | Accept the existing full POST, validate both IDs, update only vote and comment. No upsert. Test restored messages missing conversation ID. Restrict `/ui/get_feedback` to own rows for every caller, removing the [Go role-based expansion](../../../chat-history/routes/routes.go#L187). This restriction and uniform 404s change legacy behavior and require contract tests. |
| [Trace writer](../../../graphrag/app/routers/ui.py#L105), [trace reader](../../../graphrag/app/routers/ui.py#L817), [viewer](../../../graphrag-ui/src/pages/TraceLogs.tsx#L141) | `GET /ui/trace/{message_id}` requires owner **and** current global superuser. Resolve system UUID → reverse answer edge → trace, validate both conversation paths. Rebuild `username`, IDs, `user_query`, `natural_language_response`, `response_time`, `response_type`, `answered_question`, sanitized `error`, completion `timestamp` in seconds and `query_sources.agent_steps` ordered by ordinal. Return safe omission flags. Answerless traces have no public message route. The UI's synthetic export session ID and status cannot serve as database keys or execution evidence. |

**Read budgets**

- List summaries only, newest `(updated_ms, conversation_id)` first. Proposed paged contracts default to 25 and cap at 100, with an opaque integrity-protected cursor bound to principal, scope and sort position. Reauthorize each page. Activity changes can reorder results, so refresh and deduplicate by ID. A high-degree owner may still require scanning every owned conversation. Measure top-k selection before adding a maintained activity index.
- Detail starts from the tail or a validated cursor and follows `CH_PREVIOUS` in a single query. Return chronological pages. [Agent history](../../../graphrag/app/routers/ui.py#L2941) takes the latest four complete authorized pairs within the model token budget. Inspect at most 64 recent messages and pair by reply, ignoring pending turns. Return fewer pairs on sparse histories. Use the selected branch when explicit. This replaces the nested first-match scan. No per-message round trips.
- Keep legacy arrays until the UI supports cursors, full-list deletion and resume across pages. Never silently truncate. A bounded endpoint needs a coordinated rollout and explicit response-byte limits because current [sidebar behavior](../../../CODEBASE_MAP.md#9-browser-api-compatibility) fetches ten details concurrently. Large legacy responses may need an explicit size error. Pool connections, cap blocking work and timeouts, and avoid the [metrics polling path](../../../common/metrics/tg_proxy.py) for routine history calls.
- Compare with the fork baseline at 10k conversations, 100k messages and 20 sessions, including one high-degree owner, long threads and maximum traces. Record p50/p95, throughput, errors, memory, storage, contention and purge lag. Proposed p95 gates are ≤250 ms per page and ≤200 ms added persistence per turn excluding model time. Neither is measured. At 50k turns, 128 steps each would add 6.4 million step vertices and 12.8 million step links including reverses. Monitor actual fan-out and retention before sizing Community.

## Migration and changes from v0.1

- **Source gaps.** [Go records](../../../chat-history/structs/structs.go#L12) lack graph binding, sequence, version, stable identity and request lifecycle. Snapshot each SQLite store consistently with its matching server trace directory. Keep development and baseline separate. Exclude soft-deleted trees from live import. Require verified owner and graph-incarnation mapping. Never infer either from the only graph currently present or from a selected UI graph.
- **Ordering and links.** Preserve UUIDs, parents, roles, votes, comments and timestamps. Assign positions deterministically by original creation time, SQLite numeric ID then UUID, checking parent precedence. Keep reconnect roots. Quarantine invalid UUIDs, cycles, orphan or cross-scope links, conflicting duplicates and ambiguous pairings. Assign deterministic import-only turn keys. Unpaired valid questions may remain without traces.
- **Trace evidence.** Join original server JSON by system ID, owner, conversation and question parent. Generate import-only request IDs and record provenance in `metadata_json`. Use completion timestamp and elapsed seconds to estimate missing start time only with an explicit flag. Mark uncertain outcomes `LEGACY`. Never extend retention beyond the earlier of original file mtime + 30 days and completion + 30 days. Quarantine ownerless, contradictory or malformed files. Report missing and expired files separately. A UI download cannot recover stripped data.
- **Cutover.** Rehearse resumable batches and a final write freeze/delta. Reconcile counts, sanitized checksums, owners, ordering, trace links and quarantine totals before switching a single writer. Keep a protected rollback snapshot. Once new writes exist, reconcile or reverse-export before switching back. SQLite and files cannot represent every new lifecycle field. No migration was run.

**Changes from the proposal.** The fifth type replaces the embedded step array. The explicit question link supports answerless failures. A chronological chain, tail, active-turn reservation and durable receipt replace reliance on timestamps or trace retention for retries. Graph incarnation and a private deployment strengthen name-only isolation. Owner-only reports narrow the current API. The proposed Python service, UUIDs, legacy roles, 30-day trace window and performance goals remain.

**Approval boundary.** Phase 2A ends with this draft. After explicit Phase 2B approval, first validate fresh installation and reverse maintenance on a disposable Community 4.2.2 instance. Verify role separation, direct endpoint denial, two users including a knowledge superuser, agent and socket isolation, revocation, rollback under failure, concurrent retries versus delete, restart, expiry, API fixtures and workload targets before any production cutover.
