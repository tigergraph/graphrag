# Phase 3B | Write transaction validation

**Stopped at the transaction gate.** The installed mutation reported success after a 16,385-byte trace-step ID was submitted, but the step was absent and the rest of the mutation persisted. Only the synthetic probes were installed. The four history write queries and the purge query were held pending an approved recovery design.

The follow-up evaluates and tests a journal stored in TigerGraph. [Graph-native staged publication](staged/README.md)

The approved implementation and development validation are recorded separately from this transaction investigation. [Staged write implementation](IMPLEMENTATION.md)

The validation target was TigerGraph Community 4.2.2 on `tg-phase2b-history`. `ChWriteProbe` is an isolated synthetic graph that uses a copy of the validated vertex and edge definitions. The probe updates an existing owner, inserts a conversation, question and running trace, and links them. Every case uses fresh synthetic IDs. The existing `ChatHistory` graph and application source are outside the probe. [Validated schema](../../../graphrag/history_schema/ChatHistory.gsql) · [Phase 2B report](../schema/README.md) · [Phase 3A read contracts](../queries/README.md)

## Transaction checks

The probe invokes an installed GSQL mutation, then immediately issues a separate read request with `read_committed=true`. It checks the inserted vertices by primary ID, reads again after a delay and inspects persisted forward and reverse links. Both the REST response body and persisted state are checked because the query endpoint can return HTTP 200 for an execution error. [Exception behavior](https://www.tigergraph.com/docs/gsql-ref/4.2/querying/exception-statements) · [REST++ endpoints](https://www.tigergraph.com/docs/tigergraph-server/4.2/api/built-in-endpoints)

- A successful batch was visible to the first independent read. It persisted the owner update, the conversation, question and trace, and all four expected edge pairs. This measures one local request sequence.
- An explicit `RAISE` after the mutation statements returned `error:true` and code `41001`. The existing owner retained its original value and the new records and edges were absent immediately and after the delay. The test covered requests with and without an `atomic` header.
- An edge to a nonexistent endpoint was accepted. The engine can create a missing endpoint implicitly on an edge type with a reverse. This is accepted DML and does not test rollback. Production queries must independently validate both endpoints, ownership and conversation membership before issuing edge writes. [TigerGraph edge insertion behavior](https://www.tigergraph.com/docs/tigergraph-server/4.2/system-management/change-data-capture/cdc-overview)
- A late step insert with an empty ID returned HTTP 400 and `GSQL-4502`. The owner update and all earlier inserts and links were rolled back. The separate read found only the original owner.
- A late step insert with a 16,385-byte ID returned HTTP 200 and `error:false`. The owner update, conversation, question, trace and four edge pairs persisted. The follow-up read and a separate final check found zero trace steps on the probe graph. The request included `gsql-atomic-level: atomic`. TigerGraph documents that header for the built-in upsert endpoint. Its presence on an installed-query request provided no rollback guarantee in this test. [Primary key size limit](https://www.tigergraph.com/docs/gsql-ref/4.2/tutorials/gsql-101/define-a-schema) · [Atomic upsert endpoint](https://www.tigergraph.com/docs/tigergraph-server/4.2/api/upsert-rest)

The explicit abort and empty-ID rejection prove rollback for those cases. The oversized ID demonstrates that an installed query can report success with only part of the intended materialization. It does not establish the cause inside the engine or the behavior of every valid-ID mutation. The requested all-or-nothing guarantee for publishing a turn and its steps remains unverified. [Captured results](atomicity-results.json)

All four Phase 3A read queries passed again on `ChatHistory`, including owner and graph filtering, paging, bounded context and protected traces. The stored vertex IDs for all five types matched the Phase 2B fixture sets. Turn lifecycle, replay conflicts, parent validation, feedback, deletion races, crash recovery and purge behavior were not tested against write queries because the gate stopped installation.

## Proposed durable staged writes

Use a durable operation journal and a separate publication step. The existing `lifecycle_state` string can represent a temporary `WRITING` state. This is a change to the lifecycle contract that needs review. It requires no new schema field. Phase 3A queries already require `ACTIVE`, so a conversation being materialized stays out of those query results.

1. **Reserve in a durable journal.** Use a transactional journal on durable storage, such as SQLite WAL for one exclusive writer on one host. Record the verified principal, graph incarnation, conversation ID, action, expected revision, stable request ID, canonical payload digest and deterministic target IDs. Persist the bounded materialization plan or its durable reference before touching TigerGraph. Never store caller credentials. Unique scoped operation keys enforce replay and conflicting-request checks. Allocate a stable conversation ID in this reservation only for an explicit new conversation.
2. **Fence and validate the writer.** Route every mutation through one writer with a per-conversation queue. Reauthorize the caller and recheck membership, parent endpoints, revision and active turn inside the guard. Validate required attributes, sentinels and key and payload sizes before any DML. Keep the guard until the publication outcome is known. Release it during model generation. Replicas must delegate to the same writer. A process-local mutex or revision check alone cannot fence another process with database access.
3. **Hide, materialize and verify.** Set existing conversations to `WRITING` before the first staged mutation and verify that marker through an independent read. Create new conversations in `WRITING`. Apply idempotent batches by primary ID. Insert and verify vertices before creating links. An independent read must match the intended attributes, forward and reverse links, sequence, tail, terminal state and exact step ordinals. Treat any mismatch as incomplete even if the engine reported success. A verified, still-authorized caller can receive a retryable pending result while the record is hidden.
4. **Publish one verified state transition.** After verification, update the conversation vertex with the new revision, tail, active turn pointer and `ACTIVE` state as one narrowly scoped publication operation. Verify that publication boundary on 4.2.2 before adoption, including under parallel reads. Mark the journal receipt committed only once the new revision can be observed. Duplicate begin and finish requests can then return the recorded outcome. Retain a durable receipt independently of trace expiry. A failed or cancelled turn can have a terminal receipt and trace without an assistant message.
5. **Recover before accepting another mutation.** After a timeout or crash, compare the durable plan with observed IDs, edges and revision. If publication is visible and verified, finalize the receipt. If staging is incomplete, repair by deterministic ID or keep it hidden for reconciliation. A replacement writer must prevent the former writer from submitting operations and wait for any uncertain in-flight request to finish or be conclusively cancelled. Checkpoints alone cannot fence a request already executing in TigerGraph.
6. **Use the same guard for feedback and deletion.** Feedback may change only vote and comment on an existing authorized assistant message. Tombstoning publishes `DELETED` and clears the active turn through the same serialized boundary. A finish that arrives after deletion resolves to a denial. Durable receipts and the tombstone prevent stale requests from recreating a conversation or its descendants.

Acceptance for this proposal requires replay tests at every stage boundary, a late failed insert with otherwise valid IDs, and parallel readers and writers around publication and deletion. Include process-crash and lost-response tests before product integration. The design should be approved before changing the lifecycle contract.

## Maintenance contract for `ch_purge_expired`

Use a separately privileged maintenance identity on the private instance. The application writer, chat users and agents receive no purge grant. Where Community Edition's built-in roles are broader than the intended capability, enforce this separation at the private service boundary. [Community Edition access model](https://www.tigergraph.com/docs/tigergraph-server/4.2/user-access/access-control-model)

Process a bounded set of explicit trace or tombstone IDs per batch. Recheck database time, terminal state, expiry, active turn pointer and conversation membership under the same writer coordination. Skip staging and running records. For expiry, remove the linked steps and trace while retaining messages and the durable turn receipt. For a deleted conversation, keep the tombstone visible to the writer until its descendants are verified absent. Persist a checkpoint and retry by ID after interruption. Do not assume deletion of a vertex deletes descendant vertices.

Before deployment, exercise expired, fresh, running, staged and deleted cases in a disposable synthetic graph, along with retry after partial purge and a no-grant login. The maintenance contract was reviewed here. Purge execution remains pending.

## Reproduce on the disposable database

The probes are already installed on `ChWriteProbe`. Rerunning the script uses new synthetic IDs and leaves its evidence in that graph. The script exits unsuccessfully when the transaction gate fails.

```powershell
python -u tests/history/storage_probes/probe.py
```

For a fresh installation with the probe graph name available, copy the validated schema and probe into the disposable instance first.

```powershell
docker cp graphrag/history_schema/ChatHistory.gsql tg-phase2b-history:/tmp/phase2b-ChatHistory.gsql
docker cp tests/history/storage_probes/probe.gsql tg-phase2b-history:/tmp/ch-write-probe.gsql
docker exec -it tg-phase2b-history bash -i
```

```bash
pw=$(cat /tmp/phase2b-test-admin)
gsql -u tigergraph -p "$pw" ls
# Continue only if ChWriteProbe is absent.
sed -e 's/\bChatHistory\b/ChWriteProbe/g' -e 's/\bch_schema_v1\b/ch_write_probe_schema_v1/g' \
  /tmp/phase2b-ChatHistory.gsql > /tmp/ch-write-probe-schema.gsql
gsql -u tigergraph -p "$pw" /tmp/ch-write-probe-schema.gsql
gsql -u tigergraph -p "$pw" -g ChWriteProbe /tmp/ch-write-probe.gsql
gsql -u tigergraph -p "$pw" -g ChWriteProbe 'INSTALL QUERY ch_probe_mutation, ch_probe_read'
exit
```
