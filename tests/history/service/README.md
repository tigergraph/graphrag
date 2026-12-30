# Phase 4 | Python history integration

GraphRAG now initializes a private internal `HistoryService` when `HISTORY_BACKEND=tigergraph`. The default `legacy` mode continues using the existing Go history and file-trace code. Route handlers are unchanged in both modes. No router, agent-tool binding, or public history endpoint was added. The selector controls the internal service at startup and is not a public traffic cutover.

## Files and execution flow

| File | Responsibility |
| --- | --- |
| [`main.py`](../../../graphrag/app/main.py) and [`history/runtime.py`](../../../graphrag/app/history/runtime.py) | Set the selected backend in app state, initialize credentials and identity, acquire the deployment fence, recover any pending operation, and close both pools on shutdown. |
| [`history/repository.py`](../../../graphrag/app/history/repository.py), [`history/store.py`](../../../graphrag/app/history/store.py) and [`history/db.py`](../../../graphrag/app/history/db.py) | Reuse the Phase 3B implementation in its new application package. Dispatch the Phase 3A operations, stage mutations in TigerGraph, perform readback and use persistent HTTPS connections. The earlier verifier imports the same code from its new location. |
| [`history/identity.py`](../../../graphrag/app/history/identity.py) | Authenticate the caller against the knowledge authority, require an enrolled principal and accessible graph, and map them to the stable principal and graph incarnation. |
| [`history/service.py`](../../../graphrag/app/history/service.py) and [`history/adapters.py`](../../../graphrag/app/history/adapters.py) | Internal async methods offload blocking database calls. Each operation is admitted through the shared coordinator, reauthenticates the caller and projects legacy response records. |
| [`history/fence.py`](../../../graphrag/app/history/fence.py) | Hold the one shared POSIX lock for the backend lifetime. Persist clean or dirty admission state. |
| [`mcp_config.py`](../../../common/mcp_config.py) and [`client_manager.py`](../../../graphrag/app/mcp_addons/client_manager.py) | Block external MCP package installation and connections in TigerGraph mode. The pooled history client and credentials stay out of the agent registry. |
| [Phase 3A queries](../queries/README.md) | Same four scoped queries, with read-committed mode enabled by default. |

The request flow is internal service → shared coordinator → fresh caller identity and graph check → repository → Phase 3A read or Phase 3B write. Reads return sanitized status and existing field names. Mutation operations return durable receipts. The writer verifies graph records and links before publication. For a finish with a visible answer trace, it also checks that the protected trace query can see the committed result before compacting the receipt and releasing the coordinator.

Conversation and message adapters return internal pages with legacy-shaped `records` and a bounded continuation. They preserve UUIDs, `user`/`system` roles, UTC timestamps, response seconds, feedback, and nullable parent IDs. The former GORM integer `id` is null because graph records have no equivalent integer. Context uses the existing question/response pair shape. The trace adapter reconstructs the file response envelope and ordered `query_sources.agent_steps`. A future route cutover must retain browser array contracts and manage pagination and cursor scoping explicitly.

## Private connectivity and credentials

Set the options shown in the [Compose overlay example](compose.history.example.yaml). Apply it only to the trusted backend on a single deployment host. It expects two HTTPS origins, a private network with no published database port, and file-mounted credential and registry sources. Only the GraphRAG backend joins the history network. Keep the UI, nginx serving the UI, ECC, legacy history service, and agent workers off it. A private TLS proxy can terminate TLS beside TigerGraph. Restrict its history upstream paths to the installed history queries and the guarded REST++ upsert endpoint. The example does not create TLS certificates or grant any database role.

| Option | Use |
| --- | --- |
| `HISTORY_BACKEND` | `legacy` by default or `tigergraph` for internal service initialization. Invalid values and startup failures fail closed. |
| `HISTORY_TIGERGRAPH_URL`, `HISTORY_KNOWLEDGE_URL` | Distinct configured HTTPS origins. Set the latter to the approved knowledge deployment serving the caller identity realm. |
| `HISTORY_BEARER_FILE`, `HISTORY_DIGEST_KEY_FILE` | Protected history service bearer and stable server digest key. Keep both outside the repository and out of shared application configuration. |
| `HISTORY_STORAGE_CA_FILE`, `HISTORY_KNOWLEDGE_CA_FILE` | Optional CA bundles for private certificate chains. The normal trust store is used when omitted. |
| `HISTORY_IDENTITY_FILE`, `HISTORY_WRITER_FENCE_FILE` | Operator registry and shared local POSIX lock path. The lock must have a persistent parent volume that all attempted writers share. |

The history storage client maintains a connection pool with limits of eight open and four idle connections. Timeouts are 3 seconds for connect and pool, 6 seconds for write, and 12 seconds for read. TLS hostname and trust-chain verification are enabled. Redirects and environment proxies are disabled. The bearer is read from its protected file at request time and can be rotated by the deployment operator. A rejected or expired history token is an error. It never becomes a caller credential or a legacy fallback. [HTTPX client and pooling](https://www.python-httpx.org/advanced/clients/)

The writer account should have graph-local rights only. The probe uses a Community Edition `admin` grant scoped to `ChatHistory`, without a global superuser assignment. This role is broader than the methods used by the repository. Keep it behind the private service, use route allowlisting, and review privileges before production. External MCP addons are suspended in the TigerGraph profile because a subprocess in that container could otherwise read mounted secrets, and an addon connection could address the private network. The legacy profile and built-in GraphRAG tools retain their behavior. A separate sandbox and egress policy are required before enabling external addons in the private profile.

## Verified identity and graph incarnation

Caller Basic credentials and bearer tokens go to the configured knowledge authority only. Native secret credentials are exchanged there for a short-lived token. The service makes a fresh authenticated `SHOW USER` request and uses the existing GraphRAG role parser. TigerGraph 4.2.2 can return one unmarked current-user record for a low-privilege login. A multi-user response must have exactly one marked current user. Plain Basic login must match the resolved name exactly. The service then independently requests that graph's schema under the caller's credential to verify graph access. Only a current global superuser can reach the trace lookup, which still applies conversation ownership and scope. [TigerGraph GSQL REST authentication](https://www.tigergraph.com/docs/tigergraph-server/4.2/api/gsql-endpoints)

The identity file is checked on every operation. It contains a stable `realm_id`, the exact `authority_origin`, and arrays of account and graph records. Each account has `username`, `generation_id`, `principal_key`, and `active`. Each graph has `name`, `incarnation_id`, and `active`. IDs are canonical UUIDs and names are case-preserved. The backend rejects missing, disabled, duplicate or ambiguous records. Clients never supply the stable principal or graph UUID. The internal history graph is ineligible even if entered in the registry.

Native TigerGraph usernames and graph names alone do not establish account or graph generation. The operator must retire a mapping before deleting or recreating an account or graph, enroll the replacement with fresh keys, and update the registry atomically. The app cannot detect an out-of-band replacement if a stale active mapping is left in place. Preserve the same principal and incarnation only for a verified same-lineage migration. Stable issuer-and-subject mapping for additional identity providers requires an explicit enrollment adapter.

## Writer fencing and recovery

Use exactly one backend process with access to this history database. Share one `Coordinator` for every history read and write. The same lock also serializes service admission and identity verification. Startup rejects worker-count settings above one and a sibling process cannot acquire the shared lock. The lock covers database operations only. It is released before model execution, once future routes invoke begin and finish separately.

An active or uncertain writer leaves a durable `DIRTY` marker. A clean shutdown closes the service and records `CLEAN` after the coordinator drains. A replacement must hold the same shared volume and may not self-admit after a dirty exit. An operator must stop the prior writer and independently confirm its TigerGraph requests have completed or been cancelled. Only after that can the operator run `python -m history.fence --confirm-drained /var/lib/graphrag-history/writer.lock` against that mounted volume. Startup then discovers prepared work in TigerGraph and verifies recovery before admitting requests. A timeout, invalid configuration, or recovery ambiguity cannot trigger fallback to Go or files. The file contains writer lifecycle state only. The authoritative history and operation journal stay in TigerGraph.

The POSIX lock fences processes that share that inode. Do not run different hosts, volumes or services against the same history graph as independent writers. This is a single-host deployment contract rather than a distributed lock.

## Reproduce the isolated development test

```powershell
python -u tests/history/service/run_probe.py
```

The launcher uses the existing cached development backend image with current source mounted, a temporary HTTPS proxy and an ephemeral test CA on the existing private Docker network. It runs the actual FastAPI lifespan and internal service. It reads the synthetic credentials from the disposable database only to bootstrap the probe. All runtime database calls use HTTPX over TLS. Docker exec is involved in fixture provisioning and does not form part of the runtime transport or its timings. Neither test container publishes a host port. [Launcher](run_probe.py) · [Backend test and timing harness](validate_backend.py)

## Actual results

| Check | Observed evidence |
| --- | --- |
| Private TLS | The backend used two separate TLS origins for identity and history. The scoped writer performed real reads and staged writes. The history HTTPX pool handled 748 observed responses on two connections. The temporary backend and proxy were removed after testing, and the database still had no published ports. |
| Principal and graph | Native Basic, Bearer, Basic-wrapped bearer and the native secret exchange resolved to the same synthetic owner. Invalid credentials and a retired enrollment were denied. A registered graph without a caller grant was denied. Replacing the registry's incarnation key hid a still-active room, which became readable again after the original mapping was restored. |
| Adapters and isolation | Conversation, message, context, trace and feedback fields matched the tested legacy shapes. Cross-owner reads and feedback were denied. Global role and owner checks protected traces. An invalid history storage bearer surfaced a storage error without changing the selected backend. |
| Fencing and recovery | A competing process could not acquire the active writer's lock. A simulated unclean process exit persisted a dirty marker. An injected failure before edge dispatch left a prepared operation. The application refused restart until the test confirmed the former writer was drained. The next FastAPI startup recovered the operation, returned its original receipt and shut down cleanly. |
| Existing GraphRAG and history reads | A separate legacy-mode FastAPI startup passed outside the history network and without history credential mounts. The application route table still contained the existing legacy history and trace paths with no additional history route. All four Phase 3A checks passed after query reinstallation. The original 19 fixture vertex records and schema catalog matched the Phase 3B baseline. |

The first TLS run found that a protected trace could remain unreadable briefly after the physical write succeeded. Later reads showed the same trace and its two steps. Read-committed query parameters and the bounded trace-visibility check were validated in the final run. An ordinary read still returns its actual authorization result, and the write protocol blocks if the expected published trace never becomes visible. Reinstall the four current Phase 3A definitions before enabling the backend so they accept the read-committed option.

### Latency comparison

Wall-clock medians in milliseconds. Repository timing excludes caller identity work. The service measurements include fresh caller authentication, graph access checks and repository calls. Phase 4 used four successful samples per operation in each timing group. [Phase 4 raw results](results.json) · [Phase 3B Docker-exec results](../storage_probes/write-results.json)

| Operation | Phase 3B Docker exec | Phase 4 pooled TLS repository | Phase 4 internal service |
| --- | ---: | ---: | ---: |
| Begin | 5,081 | 659 | 763 |
| Finish | 4,854 | 1,026 | 879 |
| Feedback | 4,831 | 135 | 171 |
| Soft delete | 3,244 | 117 | 137 |

The repository medians fell by about 4.7× to 35.7× compared with the Docker-exec harness. The groups ran separately, so variation between service and repository medians is expected and does not measure the cost of authentication by subtraction. Phase 4 median stage times were 20 ms for journal reservation, 81 ms for final independent verification, 19 ms for publication, and 20 ms for receipt compaction. The protected trace visibility check was about 468 ms at its median and remains a material finish cost. The local begin and finish results are above the Phase 2A persistence target. The small synthetic workload and transport change do not establish production latency.

## Remaining limitations

- The probe used separate HTTPS virtual origins backed by distinct synthetic graphs and credentials on the same disposable TigerGraph instance. It validated trust-chain checks and scoped access over that topology. Cross-host firewall, certificate renewal and production secret rotation were outside this run.
- Recovery was tested through a new application lifecycle after a known, drained request failure. The Phase 3B database restart test supplies the separate persistence evidence. Distributed fencing, forced failover and power-loss recovery remain unverified. All pending writes and reads must use the same coordinator.
- The staged backend was tested through internal service calls with synthetic answers. LLM generation, public chat and trace handlers, cursor signing, live migration, and production trace redaction remain integration work. No currently running public backend was switched to the new service.
