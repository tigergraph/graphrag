# Phase 9A | History performance

## Workload and measurement

The benchmark used the Phase 8 image recorded in its validation artifact and a fresh fork build for the optimized run. Each run used a new synthetic enrollment in the disposable TigerGraph Community 4.2.2 instance. The target fixture consisted of 10,000 conversations and 100,000 messages. One principal held 9,999 conversations and the other held one. Each source conversation had five successful question and answer pairs. Bulk loading used guarded vertex and edge writes. Separate benchmark turns exercised normal staged persistence and eight-step traces.

The test used the production repository and identity service over persistent HTTPS pools. History, message, trace, feedback, deletion and chat timings used real GraphRAG HTTP routes with persistent client sockets. Context, begin and finish were timed at the internal service boundary, as those operations have no independent public route. These service timings include fresh authentication and database traffic. The concurrent runs used 20 workers with independent simultaneous requests on a shared client pool, with 400 mixed list/message reads, 40 begins and 40 finishes. The write stages used separate conversation IDs. Coordinator wait starts before acquisition and ends when the guarded service operation acquires the lock.

LLM latency was excluded. The workload used deterministic Classic history rendering with no provider calls. Per-operation percentiles describe successful elapsed times using nearest rank. Throughput counts successes per wall-clock second for the stage. Percentiles for 20 to 40 samples, especially p99, are sensitive to individual observations. Docker sampled resource use during fixture loading and the test, and Python measured backend CPU time during the timed stages.

## What changed

- The assignment phrase takes the bounded list path for the verified caller. The service also declines history requests with named owner qualifiers and excludes prior refusal text from preview and model context. Authorization continues to enforce identity, active graph incarnation, conversation ownership and the current turn. [Intent and tool grant](../../../graphrag/app/history/agent_access.py) | [Service](../../../graphrag/app/history/service.py)
- A newly reserved operation reuses its preflight snapshot and collision check under the same writer fence. Resume and restart still inspect the stored room and any existing materialization. Independent journal, marker, vertex, edge, publication and receipt verification remain in place. The protected trace query still gates receipt completion. Edge verification and protected trace visibility probe immediately, then back off from 50 ms to a maximum of 160 ms within the existing deadline. [Staged store](../../../graphrag/app/history/store.py)

## Run it

~~~powershell
python -u tests/history/benchmarks/run_benchmark.py before --image sha256:4a0af5fb28a03563fb0bb9f35127ff6dae92872a7327653e2e8dbe511e862e73
python -u tests/history/benchmarks/run_benchmark.py after
python tests/history/benchmarks/summarize.py --both
python -u tests/history/benchmarks/run_regression.py phase6
python -u tests/history/benchmarks/run_regression.py phase7
python -u tests/history/benchmarks/run_regression.py phase8
~~~

Use the existing disposable Phase 4 through 8 environment. Use the standard Phase 3A list query. The --install-list-query option compiled and installed it again on tg-phase2b-history after the optional preview experiment. The benchmark runner leaves bulk synthetic records in the disposable graph with independent enrollments. [Benchmark runner](run_benchmark.py) | [Probe](route_probe.py) | [Regression runner](run_regression.py)

## Exact assignment prompt

The optimized full-scale test returned bounded history for the first authenticated user and denied a prompt naming the second user. The warmed Phase 8 fixture also handled the exact phrase correctly. The first full-scale baseline probe had run without waiting for read visibility after bulk seeding and returned no preview. A subsequent cold probe observed a transient not_found from the context read. The harness now verifies four completed pairs before prompting. The exact phrase follows the owner-scoped list path, with named-owner qualifiers denied explicitly. [Baseline warm probe](baseline-preview-focused.json)

## Preview batching experiment

The trial added a bounded optional preview branch to the existing GSQL list query. On 40 focused reads of warm synthetic rooms, baseline p50 / p95 / p99 was 144.0 / 183.6 / 196.7 ms and the trial measured 149.5 / 188.5 / 202.9 ms. Successful throughput was 6.76 versus 6.49 operations per second, with zero recorded errors. Both ran 200 context queries. The optional branch returned zero completed pairs despite valid seed-room links and its fallback preserved the answer. The full-scale trial also used five context queries per call. The optional query branch and its service integration were discarded and the original list query was restored. [Baseline focused](baseline-preview-focused.json) | [Trial focused](preview-trial-focused.json) | [Trial full](preview-trial-full.json)

## Full-scale results

Each triplet shows p50 / p95 / p99 in milliseconds. Each run completed 828 measured operations with a recorded error rate of 0%. The optimized image was graphrag-fork/graphrag:phase9a-after-b4bda957a812-25aa0a2b9f40. [Baseline](before.json) | [Retained build](after.json)

| Workload | n per run | Before p50 / p95 / p99 ms | After p50 / p95 / p99 ms | Before / after ops/s |
| --- | ---: | ---: | ---: | ---: |
| List first page | 40 | 73.3 / 106.9 / 122.6 | 56.1 / 64.2 / 87.1 | 12.96 to 17.39 |
| List next cursor page | 40 | 56.6 / 86.7 / 95.0 | 57.2 / 81.9 / 90.7 | 16.50 to 16.48 |
| Messages | 40 | 61.8 / 81.1 / 88.6 | 58.1 / 71.7 / 86.6 | 15.73 to 16.60 |
| Context service | 40 | 43.6 / 56.8 / 95.5 | 38.5 / 53.8 / 68.2 | 21.83 to 24.70 |
| Protected trace | 40 | 73.1 / 90.2 / 105.1 | 66.7 / 79.5 / 86.4 | 13.25 to 14.72 |
| Agent history chat | 20 | 1,661.5 / 1,965.4 / 2,091.3 | 1,585.8 / 2,594.0 / 2,657.7 | 0.60 to 0.57 |
| Begin service | 32 | 829.0 / 983.2 / 986.7 | 647.2 / 1,045.0 / 1,152.7 | 1.25 to 1.37 |
| Finish service | 32 | 1,545.6 / 1,850.6 / 1,982.9 | 1,519.7 / 1,845.9 / 1,895.1 | 0.64 to 0.65 |
| Feedback | 32 | 235.1 / 313.1 / 394.8 | 152.3 / 198.3 / 209.9 | 4.12 to 6.38 |
| Delete | 32 | 198.3 / 232.9 / 280.0 | 130.3 / 177.2 / 180.9 | 4.95 to 7.33 |
| 20-way mixed reads | 400 | 1,140.1 / 1,564.1 / 2,269.9 | 787.2 / 911.3 / 948.6 | 16.22 to 24.96 |
| 20-way begins | 40 | 14,271.6 / 15,162.6 / 15,568.0 | 13,362.0 / 15,262.4 / 15,622.7 | 1.30 to 1.39 |
| 20-way finishes | 40 | 30,748.8 / 31,513.1 / 31,793.1 | 29,961.3 / 31,340.5 / 31,528.0 | 0.64 to 0.65 |

| Coordinator wait | Before p50 / p95 / p99 ms | After p50 / p95 / p99 ms |
| --- | ---: | ---: |
| 20-way mixed reads | 1,074.1 / 1,485.6 / 2,194.3 | 743.1 / 869.0 / 907.8 |
| 20-way begins | 13,295.4 / 14,402.1 / 14,508.3 | 12,719.1 / 14,583.7 / 14,741.9 |
| 20-way finishes | 29,128.9 / 29,906.1 / 30,105.0 | 28,273.6 / 29,817.3 / 29,937.4 |

| Resource | Before | After |
| --- | ---: | ---: |
| TigerGraph sampled peak memory (MiB) | 3,954.7 | 4,165.6 |
| TigerGraph sampled median CPU % | 134.3 | 84.0 |
| TigerGraph sampled peak CPU % | 257.7 | 202.6 |
| Backend container sampled peak memory (MiB) | 232.5 | 232.1 |
| Backend container sampled median CPU % | 7.5 | 4.8 |
| Backend container sampled peak CPU % | 107.1 | 106.3 |
| Backend process CPU seconds in timed stages | 27.70 | 18.46 |

Docker reports CPU above 100% when more than one core is busy. TigerGraph had an 8 GiB limit. Samples include fixture loading and test execution. The disposable instance retained prior synthetic records, so equal per-owner cardinality did not imply equal database-wide cardinality. Resource numbers and latency can also reflect other Docker activity. I/O counters in the raw samples are cumulative. Both runs reached the requested workload.

## Bottlenecks and tradeoffs

- For 32 isolated finishes, protected trace reads fell from 347 to 187 and snapshot reads fell from 573 to 450. The upsert count stayed at 224. Protected trace visibility took 655 ms at median before and 706 ms after. The p95 was 1299 and 1206 ms respectively. Adaptive polling lowers the request count and can add detection delay. A timing sample includes both the network requests and sleeping between them.

- The authentication and schema checks typically took around 10 to 12 ms combined in isolated writes. The serialized finish still held the lock for about 1.5 seconds. These measurements supported leaving fresh authorization in place without credential or role caching.

- Feedback and deletion each saved one snapshot per isolated operation. Their measured latency changes also reflect lower authority and database timings in the retained-build run. The query-only code and authorization stayed the same, so the concurrent-read improvement may reflect host or database conditions.

- Large-owner pagination measured the first and second 25-record cursor pages. It still traverses the eligible owner's relationships. The benchmark did not time full exports or deep scrolling. History lists still use one list request and up to five context queries. The full history chat path had a higher p95 even though stored-state probes decreased.

- The exclusive coordinator remains the main limit at 20 concurrent writes. Finish throughput stayed near 0.65 per second and finish p95 remained above 31 seconds. Storage visibility and the requirement to serialize writers constrained the gain.

## Regression results

All three suites passed on the image used for the retained benchmark. Both synthetic owners received their own bounded results for the exact assignment prompt. The other-owner and cross-graph cases were denied, and the agent probe found zero foreign-data markers in its checked model inputs, tool results, responses and traces. It also verified legitimate knowledge retrieval and restarted the backend. [Agent isolation](phase8-regression.json)

The authorization suite verified cursor scope, expired and revoked credentials, exact replay, conflicting replay, delete, and zero extra database writes or agent executions from denied requests. The trace suite preserved trace sanitization, expiry and answerless cancellation. A restart recovered an independently published finish after the response was deliberately discarded. Legacy SQLite and JSON trace behavior passed. [Authorization and idempotency](phase7-regression.json) | [Persistence and recovery](phase6-regression.json)

The benchmark and regression runs verified the container IDs and start times of the original deployment. Synthetic data remains on the disposable instance. No schema migration was required.
