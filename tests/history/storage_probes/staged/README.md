# Phase 3B | Graph-native staged publication

The Phase 3B probe returned success for a turn mutation that omitted an oversized step ID. An explicit abort and an empty primary ID did roll back. An edge to an absent endpoint also created a default message vertex in the installed GSQL probe. These outcomes require validation before mutation and independent readback before publication. [Phase 3B findings](../README.md) · [Transaction evidence](../atomicity-results.json)

## Recommendation

Keep the recovery journal and the authoritative history data in TigerGraph. Use one additional graph-local `CH_Operation` vertex type. Use the existing conversation state and revision fields as the publication boundary. Run one trusted, fenced writer and coordinate readers with it. Persist the intent before touching history, materialize into a hidden conversation, verify independently, then publish one conversation vertex. This is a proposed design for approval. The schema change and probes apply only to `ChStageProbe` on the disposable Community 4.2.2 instance. [Proposed journal vertex](operation.gsql) · [Validated history schema](../../../../graphrag/history_schema/ChatHistory.gsql)

| Criterion | TigerGraph operation vertex | Separate SQLite WAL journal |
| --- | --- | --- |
| Authority and recovery | TigerGraph contains the history and the durable intent needed to repair it. One backup and recovery domain must preserve both together. | SQLite could hold only intents and receipts. It would still temporarily contain a copy of pending content and require coordinated backup, replay and reconciliation with TigerGraph. |
| Idempotency and concurrency | A deterministic primary ID supports keyed replay. A TigerGraph upsert alone provides no demonstrated compare-and-set or cross-process fencing. | A native SQLite transaction and unique constraint can reserve a command on one host. The transaction cannot fence or roll back a TigerGraph request already on the server. |
| Availability | An unreachable graph blocks new reservations and publication. Recovery requires access to the same graph or a consistent restore. | A local journal can queue work while TigerGraph is unavailable. It introduces another durable file, runtime, access policy and failover problem. |
| Cost | Adds journal writes and readbacks in TigerGraph. Startup discovery scans retained journal receipts unless a suitable index is validated later. | Journal writes are local. The graph still needs the same staged visibility and readback, plus coordination between the two stores. |

## Journal contract

`CH_Operation` needs no edges. Read it by ID for retry, or enumerate pending IDs at startup under the writer fence. Reserve the ID from the verified realm principal, graph incarnation, operation kind, target conversation and stable request UUID. For explicit new requests, reserve using a distinct `new` scope and persist the server-allocated conversation ID in the reservation. Keep a stable server namespace across restarts. A matching canonical request digest returns the existing receipt. Conflicting reuse is rejected. The probe exercises deterministic reservation and compares a canonical plan digest. A production reservation should distinguish the digest of the stable incoming request from the digest of the generated materialization plan.

| Fields | Contract |
| --- | --- |
| `operation_id STRING` primary ID, `principal_key STRING`, `graph_key STRING`, `conversation_id STRING`, `operation_kind STRING`, `request_id STRING` | Stable reservation identity and immutable scope. Derive owner and graph grants from authenticated backend context. Reject arbitrary owner IDs from callers. |
| `expected_revision UINT`, `target_revision UINT` | Intended transition at precisely the expected revision. Increment once at publication. Recheck the active turn and graph binding before applying a finish. Revision is a validation check. The singleton writer provides serialization. |
| `request_digest STRING`, `plan_digest STRING`, `plan_json STRING` | Digest the canonical request and verify the complete replay plan. Store required typed values, intended vertices, both directions of each edge to verify, and deterministic IDs for the pending write. Cap serialized UTF-8 bytes before admission. The probe caps plans at 1 MiB. Compact only after a verified terminal receipt. |
| `operation_state STRING`, `result_json STRING`, `created_ms UINT`, `updated_ms UINT` | `PREPARED` persists through publication verification. `COMMITTED` and `REJECTED` carry a compact result and have no plan. On ambiguous storage outcomes keep `PREPARED` and keep affected history hidden from callers until reconciliation. |

Keep the residual receipt through the retry window and keep tombstones through the period in which a late request can arrive. Admit at most one unresolved materialization per conversation. A singleton can start with one prepared transition across the database and queue the rest as work that has yet to be admitted. This lets the writer bind a `WRITING` conversation and its old revision to one operation without adding a pointer to `CH_Conversation`. Quarantine an ambiguous match at recovery. A restored journal and graph must agree before traffic resumes. Delete or redact sensitive pending content under the same private maintenance policy as history. Phase 3A projections expose no journal fields. Give access to journal payloads only to the writer and privileged recovery process. Protect backups as history data and keep credentials and raw diagnostic secrets out of the journal.

Enforce a server-defined request validity window before receipts can expire. Reject a retry outside that window so that dropping a receipt cannot turn a stale request into a fresh reservation. Retain tombstones and compact receipts at least until all corresponding request tokens expire.

Keep this graph off generic query and ingestion routes and serve only installed, allowlisted reads through the backend. Do not give a browser or agent direct REST++ access. Community Edition may require broad built-in database roles for the writer. Keep them in the private service, deny them to all product callers, and provision separately privileged purge access. [Access control model](https://www.tigergraph.com/docs/tigergraph-server/4.2/user-access/access-control-model)

## Strict validation

- Use canonical lowercase UUIDs for conversation, message, trace, operation, principal, request and graph-incarnation IDs. Enforce ASCII syntax, byte length and non-nil identity before a lookup or write. Use an empty string only on a schema field that declares it as an absent-reference sentinel. Generate IDs on the trusted side. Require a team-approved import mapping for legacy IDs that fall outside this format.
- Generate step IDs as the trace UUID, a slash and an unpadded ordinal from 1 to 128. Maximum length is 40 ASCII bytes. Verify that the ID, `trace_id` and ordinal agree and that the retained step set is contiguous and matches the trace count. Pass slash IDs as query parameters or typed primary IDs. [Documented TigerGraph ID limit](https://www.tigergraph.com/docs/gsql-ref/4.2/ddl-and-loading/defining-a-graph-schema)
- Accept only the named forward types and typed endpoints in the validated schema. Resolve existing endpoints by primary ID. An endpoint expected to exist must have the exact owner and graph binding through its conversation, valid membership, and the role and turn identity required by that edge. Parent and predecessor sequences must decrease strictly and stay in the conversation. Ownership direction and cardinality, answer-to-question pairing, trace-question and trace-answer links, and trace-step scope must all agree with the stored scalars. Reject foreign, missing, duplicate, out-of-order and undeclared endpoints.
- Materialize expected new vertices before their edges. Verify each vertex's required attributes and declared sentinels. Issue only forward edge writes, request `vertex_must_exist=true`, and compare the exact forward and reverse links to the intended sets. Check accepted and skipped counts, error bodies, and actual persisted values. The flag is defense in depth. It cannot replace the readback. [REST upsert options](https://www.tigergraph.com/docs/tigergraph-server/4.2/api/upsert-rest)

## Lifecycle and reader coordination

| Transition | Required durable evidence | Reader behavior |
| --- | --- | --- |
| Absent → `WRITING` | Authorized, explicit new reservation with a fresh target ID, verified journal record and revision 0. Create a fully initialized hidden marker. | Omit from lists. An authorized service may return a retryable pending result for its own known reservation. |
| `ACTIVE` → `WRITING` | Drain previously admitted reads, recheck revision and scope under the writer permit, and verify the marker before changing descendants. Retain the old revision while staging. | Omit from lists and suppress messages, context and trace. Direct raw read queries return `not_found`. The backend may distinguish pending only after recent authorization. |
| `WRITING` → `ACTIVE` | Match every planned attribute and link independently. Update the conversation vertex with the target revision, last sequence, tail, active trace and published state. Check the exact vertex independently before finalizing the receipt. | New reads may expose the verified revision. |
| `ACTIVE` → `DELETED` | Serialize the tombstone update, clear the active trace ID and advance revision. Reconcile an unfinished `WRITING` operation first while keeping it hidden. | Omit from lists. Deny direct reads and late writes. Deletion is terminal and IDs are never reused. |

Keep ordinary reads behind the same trusted coordinator. The simplest initial implementation is a single durable writer process with a reader/writer permit over backend storage calls. Let already admitted readers finish before its writer starts staging. During staging, wait briefly or return an authorized pending result. Release the permit before model execution. List reads share the same admission rule so a response cannot span a staged update. Raw Phase 3A predicates provide another visibility check, but their point-in-time state check and read-committed mode do not establish a multi-statement snapshot for a read already in flight. All caller reauthorization, cursor scoping and trace role gates remain necessary. [TigerGraph read-committed semantics](https://www.tigergraph.com/docs/tigergraph-server/4.2/api/built-in-endpoints)

On a lost response, reload the journal and current conversation under the writer fence. If the exact target revision is visible, verify the plan against the graph and finalize the receipt without replaying publication. If it remains at the expected revision in `WRITING`, verify and repair by deterministic ID. A tombstone, owner change or unrelated revision denies the operation. Do not admit a replacement writer until the previous process is fenced and any in-flight TigerGraph request is drained or conclusively cancelled. The database journal provides recovery context while the writer fence controls who may change state.

## Cost and operating limits

A full staged operation can require writes and readbacks for reservation, visibility marker, vertex batch, edge batch, publication and receipt, plus authorization and any recovery checks. Verify IDs in a bounded batch to keep work proportional to planned vertices and edges. Cap trace steps, plan bytes and response size before admitting a turn. The probe checks fixture records individually for evidence. A production verifier should target typed primary-ID sets and their scoped edges in one installed read call per batch. Use the journal primary ID on routine traffic. At startup, filter unfinished records before opening the writer and treat a truncated discovery page as incomplete. Indexing is a later optimization if retained receipts make that scan expensive.

The initial singleton deliberately trades throughput for a clear safety boundary. Keep model calls outside the storage permit and measure storage latency, queue time, time hidden, and recovery duration before relaxing it. Retention must cover pending plans and retry receipts, while protecting staged payloads at rest. Clean completed plans promptly. Preserve ambiguous plans until recovery or explicit operator reconciliation.

## Validation on Community 4.2.2

| Probe | Observed result |
| --- | --- |
| Journal reservation | A repeated reservation of the same plan returned the same operation ID. Reusing it for a different plan was rejected. A valid login without a graph grant received HTTP 403 when reading the journal record. |
| Input and endpoint checks | Seven invalid inputs were rejected, including an empty ID, 16,385-byte ID, noncanonical UUID, invalid step ordinals and a cross-conversation endpoint. The guarded, non-atomic upsert returned HTTP 200 and zero accepted edges for a missing endpoint. No placeholder or invalid edge persisted. The update-only check for an absent conversation created no vertex. |
| Accepted counts versus persistence | In a separate guard check, adding the atomic header yielded a reported count of one for a missing endpoint or absent update-only target. Independent lookup still found neither target. Use exact persisted readback to decide whether a stage or publication succeeded. |
| Partial writes | Twelve forward links and the turn records had been staged with zero of the two required steps. Exact verification caught the missing steps. All four Phase 3A read copies suppressed the partial fixture. |
| Lost application acknowledgments | One subprocess sent a partial write and another sent the single-vertex publication while discarding each HTTP response. Recovery in fresh processes used the prepared plan, repaired missing records, verified the published revision and finalized a compact receipt. Another retry returned the same revision. This injects loss of the caller's acknowledgment after send. It does not model a server crash during a request. |
| Controlled database restart | Restarted the disposable container with a `PREPARED` journal and a partially populated conversation at revision 0 in `WRITING`. A fresh process located the operation by querying TigerGraph for pending records. It accepted no operation ID argument and loaded no local journal. All four read copies hid the fixture before recovery and returned complete data after publication at revision 1. [Restart recovery result](restart-results.json) |
| Concurrent readers | Four independent Phase 3A readers made 354 calls across publication using read-committed mode. There were 193 hidden responses and 161 complete responses. Published data had message positions 1–3, one complete context pair, and steps 1–2. One trace response returned the two steps out of order. The adapter should sort by step ordinal and by message sequence where applicable. This probe does not establish snapshot behavior for a pre-existing read crossing a later staged update. [Direct ordering readback](ordering-results.json) |
| Restage and deletion | The four endpoints hid a previously active conversation while revision 2 was prepared. After tombstoning at revision 3, they hid it again. Two recovery attempts from an older synthetic completion intent were denied. Its answer ID stayed absent and the previously stored records retained their values. |

The full probe tests a single writer and controlled restart of a local database. It does not establish multi-writer fencing, application-level isolation, behavior under power loss, or production throughput. The original TigerGraph container kept the same ID and start time across the disposable restart. On `ChatHistory`, the Phase 2B schema catalog and all five fixture ID sets matched the baseline, and the Phase 3A read suite passed. [Full probe result](results.json)

## Reproduction

The probes target only `ChStageProbe`. Each full run uses fresh synthetic identifiers. Receipt and graph fixtures stay on that graph as evidence.

```powershell
python -u tests/history/storage_probes/staged/probe.py
python -u tests/history/storage_probes/staged/probe.py prepare-restart
docker restart --timeout 30 tg-phase2b-history
# Wait for GSQL, REST++, GPE and GSE to become ready.
python -u tests/history/storage_probes/staged/probe.py resume-restart
```

To bootstrap a fresh probe graph, copy the Phase 2A DDL into the disposable container and replace `ChatHistory` with `ChStageProbe` and the job name with `ch_stage_schema_v1`. Apply the cloned DDL, then `operation.gsql`. Copy each Phase 3A read definition, set its target to `ChStageProbe`, and install the four copies. The current query sources already include `BOOL read_committed = true`.
