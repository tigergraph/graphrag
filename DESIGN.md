# GraphRAG TigerGraph Chat History & Trace Persistence — Design Document

**Base revision:** `tigergraph/graphrag` 2.0.4 (`b4bda957a812c1f27db0711c42328697fbef729c`)
**Status:** Implemented and validated locally on TigerGraph Community 4.2.2 (see [Phase 10B acceptance report](tests/history/e2e/README.md))

---

## 1. Chosen Approach

We migrated chat history, feedback, and execution traces from the separate Go/SQLite service (`chat-history`) and local JSON trace files into a **dedicated `ChatHistory` graph in TigerGraph**, accessed directly through an integrated Python package inside the FastAPI GraphRAG backend ([`graphrag/app/history/`](graphrag/app/history)).

| Option | Decision | Rationale |
| --- | --- | --- |
| A. Store history vertices inside each knowledge graph | Rejected | Exposes history types to schema discovery, generated GSQL/Cypher, and graph rebuilds/ingestion. |
| B. Keep the Go service and swap SQLite for TigerGraph | Rejected | Preserves the extra HTTP hop, leaves Python trace writes split across services, and requires re-securing the legacy Basic-username trust boundary. |
| **C. Dedicated `ChatHistory` graph + integrated Python service** | **Chosen** | Single authoritative repository for conversations, messages, feedback, and traces; reuses FastAPI auth and agent hooks; eliminates the legacy Go service hop; keeps knowledge graphs and ECC ingestion untouched. |

```mermaid
flowchart LR
    UI["React UI / REST / WebSocket"] --> API["FastAPI Backend"]
    API --> AUTH["Identity Authority\n(Knowledge TigerGraph TLS)"]
    API --> SVC["HistoryService + Admission\n(4 fg slots + completion lane)"]
    SVC --> FENCE["Writer Fence\n(single fenced coordinator)"]
    FENCE --> HIST[("Private ChatHistory Graph\n(TLS, no host ports)")]
    API --> AGENT["Classic / Planned / Reactive\n+ Scoped HistoryReader"]
    AGENT --> KG[("Knowledge Graph\n(restricted caller conn)")]
    AGENT -.->|"own scope only"| SVC
```

The backend connects to the knowledge authority and the private `ChatHistory` graph over distinct TLS origins. History bearer credentials are server-only and never reach the browser, LLM, or tool arguments. Legacy mode (`HISTORY_BACKEND=legacy`) remains available for side-by-side comparison, with no automatic fallback during an outage.

---

## 2. Data Model & Installed Queries

Defined in [`graphrag/history_schema/ChatHistory.gsql`](graphrag/history_schema/ChatHistory.gsql) and [`graphrag/history_schema/add_operation.gsql`](graphrag/history_schema/add_operation.gsql) (6 local vertex types, 78 verified attributes including primary IDs, 8 directed forward edges with reverse edges).

| Vertex Type | Primary ID | Purpose |
| --- | --- | --- |
| `CH_User` | `principal_key` | Immutable enrolled user UUID (no credentials or tokens). |
| `CH_Conversation` | `conversation_id` | Room metadata, immutable `owner_key`, `graph_key` (incarnation UUID), `graph_name`, `lifecycle_state` (`ACTIVE`/`WRITING`/`DELETED`), `revision_no`, `last_seq`, `tail_message_id`, `active_trace_id`. |
| `CH_Message` | `message_id` | `conversation_id`, `parent_id`, `sequence_no`, `turn_key`, `request_digest`, `turn_state`, `role_name` (`user`/`system`), content, model, timestamps, response time, feedback, and safe citations JSON. |
| `CH_Trace` | `trace_id` | Execution trace linked to conversation, question, and answer (optional until finalized), engine, `trace_state`, `started_ms`/`finished_ms`/`expires_ms`, latency, token totals, sanitized `error_code`, kept/omitted step counts, and truncation flag. |
| `CH_TraceStep` | `step_id` | Sanitized, ordered allowlisted execution step (`node_name`, `step_kind`, duration, bounded JSON metadata, token usage). |
| `CH_Operation` | `operation_id` | Additive staged-write journal holding `operation_kind`, `request_id`, expected/target revision, request/plan digests, bounded `plan_json`, `operation_state`, and receipt `result_json`. |

**Relationships (with reverse edges):**
- `CH_User -CH_OWNS-> CH_Conversation` (`CH_OWNED_BY`)
- `CH_Conversation -CH_HAS_MESSAGE-> CH_Message` (`CH_IN_CONVERSATION`)
- `CH_Message -CH_REPLIES_TO-> CH_Message` (`CH_HAS_REPLY`) and `CH_PREVIOUS` (`CH_NEXT`)
- `CH_Conversation -CH_HAS_TRACE-> CH_Trace` (`CH_TRACE_OF`)
- `CH_Trace -CH_FOR_QUESTION-> CH_Message` (`CH_QUESTION_TRACE`) and `CH_FOR_MESSAGE` (`CH_ANSWER_TRACE`)
- `CH_Trace -CH_HAS_STEP-> CH_TraceStep` (`CH_STEP_OF`)

**Installed parameterized queries (7 total, all anonymous HTTP `403` / writer HTTP `200`):**
- Reads ([`tests/history/queries/`](graphrag/history_schema/queries)): `ch_list_conversations`, `ch_get_messages`, `ch_get_context`, `ch_get_trace`
- Journal readback ([`graphrag/history_schema/readback.gsql`](graphrag/history_schema/readback.gsql)): `ch_write_snapshot`, `ch_pending_operations`
- Maintenance ([`graphrag/history_schema/queries/ch_retention.gsql`](graphrag/history_schema/queries/ch_retention.gsql)): `ch_retention`

---

## 3. Key Design Decisions

1. **Staged write journal + single fenced writer (`store.py`, `fence.py`).** Because TigerGraph 4.2.2 did not give SQL-style multi-object ACID transactions across concurrent replicas during Phase 3B probing, every mutation (`BEGIN`, `FINISH`, `FEEDBACK`, `DELETE`, `IMPORT`) writes a deterministic `CH_Operation` receipt, materializes vertices/edges while gated, independently verifies readback (vertices and both edge directions), publishes the new state, and clears `plan_json`. A POSIX file fence (`coordinator.lock`) prevents overlapping writers and marks the writer dirty on ambiguous errors until an operator confirms drain.
2. **Fresh authentication & operator enrollment (`identity.py`).** Every request resolves the caller directly against the knowledge TigerGraph authority and checks an operator-owned enrollment registry mapping usernames to immutable `principal_key` + `generation_id`, and graphs to `incarnation_id`. Ambiguous headers, expired tokens, revoked grants, or retired enrollments fail closed (`401`/`404`/`503`). No credential/role cache bypasses checks.
3. **Owner-only access with indistinguishable `404` (`service.py`, `access.py`, `pagination.py`).** List, read, resume, append, feedback, and delete bind both `principal_key` and `graph_key`. Foreign, missing, wrong-graph, and deleted rooms all return `404`. Cursor tokens are HMAC-bound to scope and type (`400` on tampering). Protected trace reads preserve the existing **owner AND global `superuser`** gate (`404` cross-owner, `403` non-superuser owner). Feedback reports are strictly owner-scoped.
4. **Server-bound agent isolation (`agent_access.py`, `history_reader.py`, `knowledge.py`).** All engines (Classic, Planned, Reactive, and Classic fallback) receive bounded context from the authorized turn only. Own-history reads use a request-local closure that accepts no caller/owner/graph override; `"Show me all conversation history."` routes to the caller's bounded list, and explicit foreign IDs or named-owner qualifiers are denied without exposing data. Generated GSQL/Cypher, registered functions, generic routes, and MCP dispatchers cannot target `ChatHistory` or carry history credentials.
5. **Trace sanitization & bounded retention (`diagnostics.py`, `maintenance.py`).** Only allowlisted node/tool/event names, durations, token counts, and citation metadata are persisted (raw prompts, SQL, intermediate reasoning, credentials, and raw errors are dropped). Traces carry an explicit `expires_ms` deadline enforced logically on read before physical cleanup. Bounded maintenance batches remove expired steps/traces and aged tombstoned room contents without dropping tombstones or compact receipts.
6. **Admission control & UI backpressure (`admission.py`, `SideMenu.tsx`).** Foreground storage operations are bounded (`HISTORY_ADMISSION_LIMIT=4`, returning HTTP `503` with `Retry-After: 1` on overflow; WS code `1013`), while already-accepted turns get a reserved completion lane. During Phase 10B browser validation, `SideMenu.tsx` was updated to cap parallel detail fetches to `2` (previously `PAGE_SIZE = 10` via `Promise.all`) and retry HTTP `503` responses honoring `Retry-After`.
7. **Offline reviewed legacy migration (`migrate_legacy.py`, `legacy_source.py`).** Because SQLite lacks graph bindings and immutable owner IDs, the importer requires a human-reviewed provenance manifest and runs `dry-run` → `apply` → `reconcile` through the same journal, quarantining unmapped, colliding, expired, or invalid rows rather than guessing.

---

## 4. Assumptions, Tradeoffs & Measured Performance

### Key tradeoffs
- **Strong consistency & safety over peak write concurrency:** Serializing mutations through one fenced writer with independent readback guarantees idempotent replay, zero duplicate inserts, and safe recovery, but limits write throughput and precludes multi-replica HA writes in this version.
- **Fresh auth over caching:** Avoiding role/credential caching eliminated stale revocation windows at a measured ~10–12 ms cost per isolated write—negligible compared to the ~1.5 s serialized finish.
- **Strict graph & identity enrollment:** Separate TLS origins and immutable `graph_key`/`principal_key` prevent cross-graph and reused-name leakage, at the cost of an operator enrollment file.
- **No silent fallback:** On history outages or dirty fences, the API fails closed with `503` instead of falling back to legacy SQLite.

### Benchmark results ([`tests/history/benchmarks/README.md`](tests/history/benchmarks/README.md))
Measured on TigerGraph Community 4.2.2 (8 GiB limit) with **10,000 conversations / 100,000 messages** (9,999 under one owner, 1 under a second), excluding LLM latency, **0% error rate across 828 ops/run**:

| Operation | Retained p50 / p95 / p99 (ms) | Throughput (ops/s) |
| --- | ---: | ---: |
| List first page (`n=40`) | 56.1 / 64.2 / 87.1 | 17.39 |
| List next cursor page (`n=40`) | 57.2 / 81.9 / 90.7 | 16.48 |
| Messages (`n=40`) | 58.1 / 71.7 / 86.6 | 16.60 |
| Context service (`n=40`) | 38.5 / 53.8 / 68.2 | 24.70 |
| Protected trace (`n=40`) | 66.7 / 79.5 / 86.4 | 14.72 |
| Begin service (`n=32`) | 647.2 / 1,045.0 / 1,152.7 | 1.37 |
| Finish service (`n=32`) | 1,519.7 / 1,845.9 / 1,895.1 | 0.65 |
| Feedback (`n=32`) | 152.3 / 198.3 / 209.9 | 6.38 |
| Delete (`n=32`) | 130.3 / 177.2 / 180.9 | 7.33 |
| 20-way mixed reads (`n=400`) | 787.2 / 911.3 / 948.6 | 24.96 |
| 20-way begins (`n=40`) | 13,362.0 / 15,262.4 / 15,622.7 | 1.39 |
| 20-way finishes (`n=40`) | 29,961.3 / 31,340.5 / 31,528.0 | 0.65 |

> **Honest limitation:** Single-operation reads are well under 100 ms p95, and isolated feedback/delete are under 210 ms p95, but the 20-way concurrent finish p95 (**31.34 s**, coordinator wait **29.82 s**) is far above the v0.1 proposal's 250 ms / 200 ms targets due to single-writer serialization and TigerGraph 4.2.2 visibility polling. This is mitigated operationally via bounded admission (`HISTORY_ADMISSION_LIMIT=4`) and `503 Retry-After: 1`.

### Remaining limitations
- Unmodified fresh-graph live structural retrieval (`live_unmodified`) returned `ok: false` because the empty graph had no registered pyTigerGraph API docs in its embedding store; with an API reference snippet (no answer data), live LLM retrieval passed (`Sable Orchard Almanac`, `SUCCEEDED`).
- Multi-user Playwright browser chat turns used `PHASE10B_DETERMINISTIC=1` for repeatability; live LLM retrieval was verified separately.
- Real customer data, production backup/restore drills, host crash mid-DB-execution, and external IdP rotation were outside local validation scope.
- Backend regression suites (`phase6`–`phase10a`) ran on the identical backend `source_sha256` before the frontend-only `SideMenu.tsx` edit.
- Future production scaling path: move coordination to a distributed lease/queue or a database engine offering native multi-object transactions for concurrent writes while keeping the exact same `HistoryService` and authorization interface.
