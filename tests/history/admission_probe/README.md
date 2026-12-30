# Phase 9A.1 | Coordinator contention and recovery

## Scope

The probe runs the immutable Phase 9A image against TigerGraph Community 4.2.2 on the disposable history instance. It uses the real HistoryService, two synthetic principal enrollments, fresh graph authorization, persistent HTTPS pools, and the existing OS writer fence. It measures eight-step finishes at the internal service boundary. Model execution and browser traffic are outside the timing. The fork's application source and graph schema are outside the experiment. [Phase 9A measurements](../benchmarks/after.json) | [Probe](route_probe.py) | [Runner](run_probe.py)

## What the current coordinator protects

- The service takes the repository's reentrant lock before authenticating or loading registry state. The same guard covers owner checks, graph incarnation, any context reads, revision and receipt lookup, and an entire mutation. Message pages, owner-wide lists, feedback reports and protected trace lookups also use this guard. Agent execution runs between begin and finish. [Service guard](../../../graphrag/app/history/service.py#L31) | [Repository access](../../../graphrag/app/history/repository.py#L15) | [Turn execution](../../../graphrag/app/history/integration.py)
- A mutation reserves and verifies a PREPARED operation, marks the room WRITING, materializes and verifies vertices and links, publishes the room, verifies the protected trace query, and commits the receipt. The global ready flag blocks service operations after an unknown outcome. The independently verified ACTIVE marker precedes trace-query visibility and receipt publication. [Mutation admission](../../../graphrag/app/history/store.py#L180) | [Publication and trace visibility](../../../graphrag/app/history/store.py#L301)
- Startup acquires the OS fence before looking for prepared records. The pending query returns at most two rows to distinguish one recoverable plan from an ambiguous outcome. The current startup logic intentionally stops on two or more. The fence protects the process boundary. It does not establish ordering among operations inside that process. [Runtime startup](../../../graphrag/app/history/runtime.py#L29) | [Recovery](../../../graphrag/app/history/store.py#L112) | [Pending query](../../../graphrag/history_schema/readback.gsql#L116) | [Fence](../../../graphrag/app/history/fence.py)

For 20 concurrent finishes in Phase 9A, p95 end-to-end service time was 31.34 s and p95 lock wait was 29.82 s. Isolated finish p50 was 1.52 s, of which protected trace visibility took 706 ms at median in a separate stage summary. Across 32 isolated finishes the optimized build sent 187 protected trace reads and 450 write snapshots. The two authorization calls typically took about 10 to 12 ms combined. The database and the time awaiting its read visibility dominate the serialized service time. [Phase 9A report](../benchmarks/README.md)

## Constraints on conversation-scoped coordination

| Dependency | Required property |
| --- | --- |
| Canonical room key | On an existing conversation, authenticate and verify the effective owner and graph under the applicable exclusion. New begin and replay need the same lock for their deterministic room ID, including the existing-room replay of the initial request. Recheck room and receipt state after acquisition. |
| Shared principal vertex | The first two begins for one principal can both plan to create CH_User before either publishes. A room-local lock does not serialize that create-only conflict. The prototype only finishes existing rooms. |
| Journal and fence | Keep one complete plan per room and recover every prepared plan after stopping and draining the prior process. The existing two-row pending query is a guard against ambiguity. A new recovery mechanism would need a bounded enumeration, per-room validation, cross-room conflict handling and a fail-closed policy for unknown outcomes. |
| Readers and authorization | Ownership, graph-incarnation checks and trace role gates still apply. Point reads need a defined view across the marker, publication and receipt gap. Multi-page owner history, feedback reports and agent lists touch multiple rooms. Concurrent writers can change those results between queries. The identity registry also relies on serialized access to its remembered mappings. |
| Delete and in-flight turns | Same-room finish, delete, feedback, retries and orphan cancellation need common exclusion. The service must keep its in-memory turn claims consistent with the journal. Deletion after publish and before verified trace visibility could otherwise leave a finish that cannot pass its existing verification on recovery. |

[New-room and replay routing](../../../graphrag/app/history/service.py#L161) | [Shared user creation](../../../graphrag/app/history/store.py#L374) | [Registry state](../../../graphrag/app/history/identity.py#L61) | [Protected lookup](../../../graphrag/app/history/service.py#L285) | [Delete](../../../graphrag/app/history/store.py#L528)

## Probe design

Three waves each finish 20 independent existing rooms, sharing the same private database and alternating the two synthetic callers. The first uses the current coordinator with 20 workers. The second keeps it with four admitted workers and measures queue time from submission for all 20 jobs. The third uses four workers and a separate repository lock per exact fixture room while holding one process fence. The registry stays serialized in the test. All normal stage readbacks and receipt checks still execute. Each result is re-read for revision, two message IDs, a committed receipt, eight visible trace steps, and foreign owner rejection.

The failure case interrupts two known fixture finishes after their network requests returned. One interruption occurs after independently read-back publication, at the protected trace check. The other occurs while WRITING after marker verification. A probe-only read path checks both rooms and a steady room while those stages are held. A replacement process tries standard startup. A tightly scoped fixture cleanup can replay the two recorded plans under the OS fence. This is a test of recoverability of two disjoint records, with explicit fixture knowledge and a prior drain, using internal test hooks.

Timing captures operation entry, coordinator wait, coordinator hold, stage time and simulated caller time starting at burst submission. A four-worker service p95 excludes the queued work at the test client, while burst p95 includes it. Results apply to one local run and a focused workload. [Probe source](route_probe.py)

~~~powershell
python -u tests/history/admission_probe/run_probe.py
~~~

## Measured results

Each wave completed all 20 finishes and passed the persisted message, journal receipt, trace and ownership checks. Time is shown in seconds. Burst p95 includes the client queue, so it is comparable across the three waves. The admitted service p95 begins once a worker picks up an operation. [Raw results](results.json)

| Strategy | Burst p95 | Admitted service p95 | Lock wait p95 | Lock hold p50 | Finishes/s | Peak overlapping journal stages |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Global coordinator, 20 workers | 29.26 | 29.25 | 27.83 | 1.50 | 0.652 | 1 |
| Global coordinator, four workers | 28.05 | 6.30 | 4.85 | 1.42 | 0.679 | 1 |
| Room-local prototype, four workers | 24.16 | 6.29 | <0.01 | 4.66 | 0.817 | 4 |

| Strategy | Verified storage upserts | Snapshot requests | Protected trace probes | Trace visibility p50 / p95 |
| --- | ---: | ---: | ---: | ---: |
| Global coordinator, 20 workers | 140 | 270 | 127 | 0.83 / 1.33 s |
| Global coordinator, four workers | 140 | 270 | 116 | 0.67 / 1.05 s |
| Room-local prototype, four workers | 140 | 334 | 406 | 3.41 / 4.75 s |

The scoped prototype gained about 20% throughput versus the four-worker global run while increasing protected trace probes per finish by 3.5 times, from 5.8 to 20.3. Edge verification p95 rose from 1.39 to 3.26 s. The 4.75 s trace-visibility p95 approached the existing five-second polling deadline. That experiment supports overlapping storage work at the transport level for this particular fixture. The higher polling cost and stage latency show that removing the application lock does not remove contention in TigerGraph. The experiment did not isolate a cause inside the database. Each setting was run once, in order, with a fresh cohort, so the small throughput difference between the two global runs should not be attributed to the worker cap.

### Interruption and recovery

1. The independent-room prototype left two PREPARED records after both requests had drained. A room with a verified WRITING marker was absent from its owner's point read and list. The ACTIVE room exposed its answer to its owner through the probe-only read path, even though the first protected trace check still failed and no receipt had committed. An unrelated room remained readable, and a foreign room returned not_found.
2. After stopping the experiment process and confirming its fence was drained, normal startup returned ambiguous_pending_operations. A second attempt without acknowledging the dirty fence returned history_writer_drain_required. A competing writer while the original fence was held was also denied.
3. The cleanup process took that same fence, found exactly the two recorded fixture IDs, and replayed each verified plan serially. Normal startup then succeeded. Both original requests replayed their committed receipts and exposed one answer and eight trace steps each. After restart, foreign deletion was denied. Owner deletion of a separate active room prevented a late finish and hid that room. The pending count returned to zero. [Recovery evidence](results.json)

The cleanup uses prior knowledge of exactly two disjoint fixtures. It provides no startup or production recovery procedure. The test covered existing-room finishes and one delete-before-finish ordering. It did not establish safe concurrent first creation for a shared CH_User, arbitrary overlapping feedback and deletion, consistent multi-page read snapshots, or continued admission after an unknown write outcome.

## Alternatives and recommendation

| Alternative | Assessment |
| --- | --- |
| Continue with one coordinator and bound admission | Four active workers brought p95 in-service wait down to 4.85 s while the burst still took 28.05 s at p95. Keeping a short admission queue protects backend workers. The excess wait must stay visible at ingress or the caller, since the write capacity stays about the same. |
| Drop the lock only during trace polling | If admission remains closed, this merely changes where work waits. If another mutation starts, it can create a second PREPARED record or delete the already published room before its finish becomes verifiable. The observed publication gap and failed restart apply directly. |
| Shared reader coordination with one writer | Could allow read-only requests to overlap each other after registry and page-consistency changes. A writer still excludes readers during the critical window. It would not materially address finish throughput, so this review did not prototype it. |
| Add room locks and support overlapping transactions | The prototype showed a modest burst improvement with high verification load. It also exposed a concrete startup failure. A production design would need bounded multi-record recovery, coordinated readers, a shared-principal creation rule, and per-room admission covering initial ID aliases, replay, feedback, delete and orphan cancellation. |
| Overlap authentication or adjust polling again | Phase 9A measured small authorization cost relative to the lock hold. Moving it earlier would also require addressing freshness and registry ordering. Fewer polls are useful for load, but longer polling intervals can add detection delay. The existing backoff is the measured configuration used here. |

**Retain the single fenced coordinator.** Use four concurrently admitted storage-heavy requests as a local starting point for pacing new work. It is a queue-management limit for this benchmark, with admission before turn creation and completion and idempotent retries preserved for accepted work. Plan around approximately 0.65 serialized eight-step finishes per second in the tested configuration. This is a measured local capacity, with less headroom when reads, begin, feedback and delete share the queue. The 20-request burst still takes tens of seconds. The room-lock experiment does not justify widening the supported write concurrency.

The original deployment container IDs and start times matched before and after. Synthetic records remain on the disposable database. Application source and the stored schema were left unchanged.
