# Phase 9B | Reliability and retention

## Configuration

Set these variables on the single fenced TigerGraph history backend. These settings use whole seconds and take effect at startup. [Configuration and lifecycle](../../../graphrag/app/history/runtime.py)

| Variable | Default | Valid values | Effect |
| --- | ---: | --- | --- |
| HISTORY_TRACE_RETENTION_SECONDS | 2592000 (30 days) | 60 to 31536000 | Finish and deletion-triggered cancellation persist a trace expiration at completion time plus this interval. Previously stored expiration times remain effective. |
| HISTORY_DELETE_GRACE_SECONDS | 604800 (7 days) | 0 to 31536000 | Minimum age of a conversation tombstone before its conversation data can be physically removed. |
| HISTORY_CLEANUP_BATCH_SIZE | 16 | 1 to 32 | Maximum vertices selected and independently checked in one batch. |
| HISTORY_MAINTENANCE_INTERVAL_SECONDS | 0 | 0 to 86400 | A positive value enables the background worker. Each tick attempts one expiry batch and one deleted-room batch. Zero disables physical cleanup. Logical expiry and deletion still apply. |
| HISTORY_ADMISSION_LIMIT | 4 | 1 to 32 | Maximum foreground history operations admitted to storage, including operations waiting for the coordinator. |
| HISTORY_MAX_ACTIVE_TURNS | 4 | 1 to 32 | Maximum newly opened turns accepted for concurrent model work. Existing receipts and authorized replay retain their checks. |

The backend measures and configures trace retention for the TigerGraph history store. Legacy trace file and SQLite behavior follow the previous path. Existing trace reads use the TigerGraph clock with the Phase 6 conservative rounding. Physical cleanup has its own eligibility check on the TigerGraph clock. Keep the application host and database clocks synchronized.

## Data lifecycle

| Data | Treatment |
| --- | --- |
| Expired terminal trace in an idle active room | Hide it through the protected read query as soon as its expiration cutoff applies. On a maintenance tick, select a bounded number of steps, remove and verify them, and remove the trace only when its steps are gone. User and assistant message vertices remain. |
| Soft-deleted conversation | The existing staged deletion publishes a tombstone and cancels its active turn. The GC waits for the configured grace period, deletes terminal traces and their steps, then deletes a bounded number of messages after that room's traces are gone. |
| Tombstone, owner, operation receipts | Keep them indefinitely. There is no verified upper bound on retry age. Receipt matching, stable IDs and tombstone checks keep old requests from recreating a deleted room. Tombstones and compact receipts still contain metadata such as keys and timestamps. |
| Running turns or unresolved writes | Skip rooms with an active turn. The application checks the journal and the maintenance query independently refuses a prepared operation. The maintenance scheduler uses the same writer fence and coordinator. |

The installed maintenance query picks one eligible trace or tombstone scope and prints IDs only. Applying a batch requires the same eligible vertex set, and performs a database-side pending check again. The backend validates typed IDs and verifies absence of each selected primary ID through the independent snapshot query. It counts cleanup only after verification. TigerGraph documents removal of incident relationships on vertex deletion. [GSQL deletion semantics](https://docs.tigergraph.com/gsql-ref/4.2/querying/data-modification-statements) | [Cleanup query](../../../graphrag/history_schema/queries/ch_retention.gsql) | [Coordinator and verification](../../../graphrag/app/history/maintenance.py)

Batches have no new journal vertex. They are irreversible deletes of already hidden or expired data with deterministic eligibility checks. The next selection is based on the remaining vertices. A partial batch can be retried after a drained restart. The application fails closed after an unknown outcome. It never marks a budget or transport error as a confirmed deletion.

## Admission and overload

A foreground request either receives one of four storage slots or fails promptly with HTTP 503 and Retry-After: 1. WebSocket overload closes the socket with retryable code 1013. Retrying an already accepted turn requires its original idempotency key. A rejected new request leaves no reservation. A request cancelled after admission keeps its slot until its worker finishes. Fresh identity checks still run before storage operations.

Accepted turns have an independent one-worker completion path for success and cancellation. The dispatcher favors a completion already waiting over another foreground operation. A currently running database operation finishes before the next operation enters. The repository's existing global lock still serializes publication, recovery and maintenance. Maintenance yields when the dispatcher is busy. This bounds the number of admitted requests, and the four-slot default is an operating starting point. [Admission dispatcher](../../../graphrag/app/history/admission.py) | [Service and completion](../../../graphrag/app/history/service.py) | [HTTP status mapping](../../../graphrag/app/history/integration.py)

## Operations

1. Install graphrag/history_schema/queries/ch_retention.gsql as an installed query on the private ChatHistory graph using the deployment's normal GSQL installation procedure. The validation runner's --install-only option targets tg-phase2b-history, the disposable fixture.
2. Keep the history database and query route private. Run only the existing single worker with the shared fence volume. Allow the new named query through the trusted backend's private proxy before enabling a nonzero interval. The scheduler uses the existing backend database credential. No HTTP maintenance API was added.
3. Monitor graphrag_history_queue_wait_seconds by foreground or completion lane, graphrag_history_admission_rejections_total by resource, graphrag_history_pending_operations, graphrag_history_recovery_failures_total, and graphrag_history_cleanup_batches_total, graphrag_history_cleanup_vertices_total and graphrag_history_cleanup_seconds. Pending -1 means unknown, and 2 means at least two. A failed startup increments its local recovery counter and emits a startup failure. A process that exits before being scraped needs startup logs or deployment health alerts.
4. A storage or maintenance failure can make the writer dirty. Stop the old writer and verify its outstanding TigerGraph requests have fully drained. Use the existing operator confirmation against the shared fence volume. Start one replacement, which verifies the journal before serving and resumes cleanup from existing graph state. Stop and investigate an ambiguous journal state. [Writer coordination and recovery](../service/README.md)
5. Inspect sustained blocked cleanup outcomes. Missing or inconsistent containment, a nonterminal descendant, or delayed graph visibility can defer a batch. Retention does not replace a history backup and age-based deletion does not erase former copies in backups. The query bounds mutation size, while discovering the oldest eligible candidates and deleting incident edges can still cost more on a large graph. Tune batch size and interval from observed backlog and load.

The developer runner installs on the disposable instance, rebuilds the current source, and exercises real HTTP, staged storage operations and isolated restarts with synthetic principals.

~~~powershell
python -u tests/history/retention/run_validation.py --install
~~~

## Validation evidence

The fork backend was rebuilt as graphrag-fork/graphrag:phase9b-b4bda957a812-7d4e9ee693b4. The runner used only two newly enrolled synthetic principals for maintenance selections. The real TLS transport, installed GSQL queries, existing staged journal, and OS fence were in use. Agent output in the route fixture was deterministic.

| Probe | Observed result |
| --- | --- |
| Configured expiry | A fixture finish persisted a 120-second interval. Its trace returned 404 after applying a synthetic elapsed expiration, even before physical removal. An ordinary caller received 403 for the protected trace. Cleanup skipped the room while a later turn was active. |
| Bounds and protected targets | The first trace batch removed two of five step vertices. A mismatched candidate set performed no deletion. A one-hour grace protected the young tombstone. A pending journal prevented both the scheduler and the installed query from starting cleanup. Normal fenced journal recovery republished that known reservation. |
| Restart | TigerGraph applied two step deletes and the probe discarded the acknowledgement after the request drained. The history API returned 503 while the writer was dirty. After confirming the drain and replacing the process, the scheduler removed the remaining step and began the deleted room's cleanup. One more expiry batch removed the trace. Three more deleted-room batches removed its remaining contents. Repeats returned idle. |
| Persistence and replay | The expired trace's user and assistant messages remained. The aged deleted room lost all its messages and traces, including its cancelled active question's trace. The tombstone and both compact receipts remained. The original create key returned 404, and the original delete key replayed successfully. The young tombstone and other owner's content remained. |
| Overload | Four reads held the foreground capacity. The next HTTP turn returned 503 with Retry-After: 1, and its reserved ID did not exist. An accepted turn used the completion lane while all four foreground slots were occupied. Its replay returned the same answer, and the rejected request succeeded when retried later. Four open model turns exhausted the separately configurable turn limit. |
| Metrics and legacy mode | The probe observed queue wait samples, rejected requests, cleanup failures and confirmed deletes, and pending state returning from unknown to zero. Legacy HTTP and WebSocket chat wrote SQLite history and JSON traces. TigerGraph runs left SQLite and trace files untouched. Original deployment container IDs and start times matched. |

An early run stopped safely after deleting the last step. In a follow-up read of that exact synthetic trace, TigerGraph 4.2.2 reported a step out-degree of three, zero traversable steps and zero REST++ step edges. The final query uses live adjacency to verify that no descendants remain before advancing cleanup. The retained probe passed the previously stalled path. [Raw results](results.json) | [Route probe](route_probe.py)

To repeat the existing trace, authorization and agent-isolation suites on the exact image recorded by the retention probe, run this after the retention fixture succeeds.

~~~powershell
python -u tests/history/retention/run_validation.py --regressions
~~~

For dirty shutdown recovery, run the already documented operator acknowledgement from a trusted container with the same fence volume after confirming that the previous writer and all TigerGraph requests have drained.

~~~bash
python -m history.fence --confirm-drained /run/history-fence/coordinator.lock
~~~

Treat the admission settings as load controls. A long in-progress operation can still consume the only writer for seconds. A 503 can also indicate recovery-required rather than normal overload. Use Retry-After and the pending and failure metrics to distinguish the cases. Installed queries and long autoscheduled maintenance intervals should be coordinated with operator backups and with the validated single process. The probe deliberately discarded responses after observing that the corresponding requests had drained. It did not simulate a host failure with a TigerGraph request still running.

The prior phase suites passed on the same immutable image. The trace suite recovered a lost FINISH response after restart and preserved answerless cancellation and trace authorization. The security suite observed zero additional database writes from denied or exact replay requests. The agent suite verified owner-only history for two users with no foreign markers, plus normal knowledge retrieval. Each suite also passed its legacy fixture. [Trace and restart](phase6-regression.json) | [Authorization and replay](phase7-regression.json) | [Agent isolation](phase8-regression.json)
