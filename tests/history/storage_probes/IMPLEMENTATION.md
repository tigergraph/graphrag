# Phase 3B | Standalone staged history writes

The development `ChatHistory` graph uses the approved graph-native journal. The additive local schema job adds `CH_Operation` and preserves the five original types. The write interface runs separately from GraphRAG. [Approved design and probe results](staged/README.md) · [Additive schema job](../../../graphrag/history_schema/add_operation.gsql)

## Interface

Create one `GraphDB` with a private bearer-authenticated transport, and share one `Coordinator` across every read and write in the sole backend process. Supply a stable secret of at least 32 bytes for request digests. Construct `Scope` only after verifying the principal and the current permitted graph incarnation. These objects must stay in trusted backend code. `recover_pending(writer_fenced=True)` is an operator assertion that the previous writer has been stopped and its requests have drained. The flag does not fence a process or cancel an outstanding database request. [Transport and data access](../../../graphrag/app/history/db.py) · [Staged interface](../../../graphrag/app/history/store.py)

| Operation | Required preconditions | Published outcome |
| --- | --- | --- |
| `begin_turn` | Explicit `new=True` and revision 0 for creation. For append, require an owned active conversation in scope at the expected revision, with no active turn. An optional parent is an existing earlier system message in the same conversation. | Stable conversation, question and trace IDs. Append the question, create a running trace, and publish the new sequence, tail, active trace and revision. |
| `finish_turn` | Owned active conversation, expected revision, exact active trace ID, and matching running question and trace links. The question must be the conversation tail. | Commit the terminal state, bounded execution steps, and an optional assistant message. Success requires an answer. Failure and cancellation can finish without an answer. Clear the active pointer. |
| `update_feedback` | Owned active conversation at the expected revision, no running turn, and an existing system message linked to that conversation. | Set numeric vote and comment, update activity and advance revision. A request retry returns its existing receipt. |
| `soft_delete` | Owned active conversation at the expected revision. A running turn can be tombstoned. | Publish `DELETED`, clear the active pointer and advance revision. The tombstone remains visible to recovery and denies future content access and completion. |

Every mutating input carries a stable request UUID. The operation key scopes it to the verified principal, graph, action and conversation or explicit-new scope. The canonical request is authenticated by a keyed digest. A matching retry returns its recorded revision and IDs. A different payload for that operation ID raises a conflict. Committed receipts contain IDs and status. Their materialization plans are cleared after verified publication.

## Database operations and visibility

The Python coordinator uses guarded REST++ upserts for individual stages. `ch_write_snapshot` supplies bounded primary-ID readback, membership degrees and matching forward and reverse links. `ch_pending_operations` returns up to two prepared IDs. The singleton admits one unresolved command. Finding two blocks recovery for operator reconciliation. The GSQL queries are privileged and must stay off browser, agent and generic graph routes. [Readback and recovery queries](../../../graphrag/history_schema/readback.gsql) · [TigerGraph REST upsert options](https://www.tigergraph.com/docs/tigergraph-server/4.2/api/upsert-rest)

The graph holds the journal and authoritative history. First persist and verify a prepared command. Set the room to `WRITING` and verify that marker while holding the shared coordinator. Materialize validated vertices before guarded forward edges. Independently compare required attributes, membership and both directions of the planned edges. Publish the conversation as one verified vertex update, then compact the receipt. Recovery compares the conversation and records with the immutable journal plan. It repairs missing materialization or finalizes an already published receipt. Ambiguous outcomes block the coordinator until fenced recovery.

Read methods reuse the four Phase 3A endpoints under the same lock. They explicitly sort conversation summaries, message rows and trace steps before returning. All four queries hide staged and deleted rooms. The future service must route all readers and writers through the same coordinator and reauthorize caller identity and graph scope. The lock covers storage calls and is released between begin and finish while model work runs.

## Installation and verification

Use the private development instance only. Capture the existing schema and exact fixture records before running the schema job. On this instance the snapshot is available at `/tmp/ch-operation-baseline.json`. Apply `history/add_operation.gsql` once and wait for existing-query reinstallation. Load `history/readback.gsql` in `ChatHistory`, then run `INSTALL QUERY ch_write_snapshot, ch_pending_operations`. Keep REST++ and GSQL authentication enabled.

```powershell
python -u tests/history/storage_probes/verify_writes.py
python -u tests/history/storage_probes/verify_writes.py prepare-restart
docker restart --timeout 30 tg-phase2b-history
# Wait for GSQL, REST++, GPE and GSE to be online.
python -u tests/history/storage_probes/verify_writes.py resume-restart
```

The live suite uses the disposable container and fresh synthetic IDs. It checks the saved Phase 2B attributes and catalog. The test credential is read only through the private container. The test digest key is for reproducible synthetic results.

## Files

| File | Purpose |
| --- | --- |
| [`history/__init__.py`](../../../graphrag/app/history/__init__.py) | Imports for the standalone package, moved into the application in Phase 4. |
| [`history/db.py`](../../../graphrag/app/history/db.py) | HTTP transport, allowlisted query dispatch, typed snapshots and guarded staged upserts. |
| [`history/store.py`](../../../graphrag/app/history/store.py) | Coordinator, request validation, business operations, publication, recovery and sorted reads. |
| [`history/add_operation.gsql`](../../../graphrag/history_schema/add_operation.gsql) | Additive local journal vertex schema. |
| [`history/readback.gsql`](../../../graphrag/history_schema/readback.gsql) | Writer-only readback and pending-operation discovery. |
| [`verify_writes.py`](verify_writes.py) | Disposable synthetic integration and restart tests. |

## Observed results

- The additive schema job moved the local graph to version 2 and reinstalled all four Phase 3A queries. It took 153 seconds on the disposable instance. The catalog matched its baseline after excluding the new type, and all 19 saved fixture vertices retained their exact attributes.
- Live cases covered explicit creation, successful and answerless terminal turns, ordered message and trace responses, request replays and conflicts, wrong owner and graph, missing and foreign parents, stale revisions, unauthorized feedback and deletion, and a tombstone winning over late completion. Two concurrent begins through the same coordinator produced one accepted mutation and one revision conflict.
- A fault before the edge batch left the room in `WRITING` and the direct read endpoint withheld its messages. Fenced recovery rebuilt the missing links. A dropped reply after publication left the room `ACTIVE`. Recovery made one mutation request to finalize the receipt and left the published revision unchanged.
- A prepared business operation survived stopping and starting the development database. Docker's initial restart request reported a missed exit event. Inspection showed the container had exited, so it was started with the same ID and `tg-phase2b-data` volume. A fresh Python process discovered the pending record with no operation ID argument, completed revision 1, cleared the plan and read the published question. The knowledge database kept its original start time. [Restart evidence](write-restart-results.json)
- Final readback matched all 60 original forward and reverse link instances. The Phase 3A read suite passed after restart. Both privileged readback endpoints denied the no-grant login with HTTP 403, and the pending-operation query returned an empty set.

### Development latency

Measured wall time from Python over the Docker-exec test transport, excluding model work. Values are medians in milliseconds from the synthetic lifecycle run.

| Operation | Median ms |
| --- | ---: |
| Begin | 5,081 |
| Finish | 4,854 |
| Feedback | 4,831 |
| Soft delete | 3,244 |

| Staged work | Median ms |
| --- | ---: |
| Reserve journal and verify receipt | 576 |
| Hide conversation and read back marker | 531 |
| Materialize and verify vertex payloads | 1,088 |
| Final verification of staged records and links | 275 |
| Publish and read back revision | 573 |
| Compact journal and verify receipt | 555 |

Journal reservation and compaction together account for roughly 1.13 seconds at their stage medians. Final verification and publication account for another 0.85 seconds, in addition to hidden-marker and materialization costs. Stage medians are independent and do not add up exactly to per-operation medians. Each test request launches Docker exec and curl, so these numbers include process and transport overhead. They exceed the earlier 200 ms proposed persistence target. The sample is too small for a production percentile or throughput claim. [Raw timing and recovery evidence](write-results.json) · [Phase 2A performance goals](../schema/design_notes.md#api-compatibility-and-cost)

## Remaining limits

- One externally fenced process must own writes, recovery and coordinated reads. Revision and scope checks do not provide compare-and-set across processes. A replacement writer must wait for in-flight requests to drain before recovering. A timeout or readback mismatch stops traffic through that coordinator until recovery completes.
- Startup reads at most two pending results and refuses ambiguous recovery. The query may scan retained receipts. Readback bounds candidate IDs and projects matching links, but edge traversal cost can still depend on the degree of a matching source. A persistent HTTP transport and workload benchmarks are future performance work.
- The reader contract preserves trace-role assertions and stable response ordering. Route-level authorization, cursor signing, redaction policy, credential provisioning and multi-process deployment tests are integration work. These APIs accept already authenticated scope and sanitized trace payloads.
- Receipts are retained, and the maintenance and purge contract remains provisional. No production retention or crash/power-loss guarantee has been established. This phase uses controlled restart and injected transport faults. GraphRAG route integration belongs to Phase 4.
