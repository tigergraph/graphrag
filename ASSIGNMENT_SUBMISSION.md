# GraphRAG Enhancement Assignment — Submission Guide

This repository implements the assignment described in [Assignment_resources/Assignment_context.txt](Assignment_resources/Assignment_context.txt) on top of `tigergraph/graphrag` 2.0.4 (`b4bda957a812c1f27db0711c42328697fbef729c`).

For architecture, schema, design decisions, tradeoffs, and benchmark numbers, see **[DESIGN.md](DESIGN.md)**. For the full Phase 10B acceptance matrix and screenshots, see **[tests/history/e2e/README.md](tests/history/e2e/README.md)**.

---

## 1. Requirements & Evidence Map

| Requirement | Status | Evidence |
| --- | --- | --- |
| Task 1: Chat history & trace persistence in TigerGraph | Complete | [graphrag/history_schema/ChatHistory.gsql](graphrag/history_schema/ChatHistory.gsql), [graphrag/history_schema/add_operation.gsql](graphrag/history_schema/add_operation.gsql), [graphrag/app/history/](graphrag/app/history), [phase6-regression.json](tests/history/e2e/phase6-regression.json), [browser-results.json](tests/history/e2e/browser-results.json) (`legacy_trace_files_created: 0`) |
| Task 2: Conversation access control | Complete | [identity.py](graphrag/app/history/identity.py), [service.py](graphrag/app/history/service.py), [access.py](graphrag/app/history/access.py), [phase7-regression.json](tests/history/e2e/phase7-regression.json), [api-examples.json](tests/history/e2e/api-examples.json) |
| Task 3: Agent access restrictions | Complete | [agent_access.py](graphrag/app/history/agent_access.py), [history_reader.py](graphrag/app/agent/history_reader.py), [knowledge.py](graphrag/app/history/knowledge.py), [phase8-regression.json](tests/history/e2e/phase8-regression.json), [Screenshot 03](tests/history/e2e/screenshots/03-authorized-history-prompt.png), [Screenshot 04](tests/history/e2e/screenshots/04-foreign-history-denied.png) |
| Legacy SQLite/trace migration | Complete (synthetic) | [migrate_legacy.py](graphrag/app/history/migrate_legacy.py), [legacy_source.py](graphrag/app/history/legacy_source.py), [tests/history/migration/README.md](tests/history/migration/README.md), [Screenshot 07](tests/history/e2e/screenshots/07-migrated-history.png), [Screenshot 08](tests/history/e2e/screenshots/08-migrated-agent-read.png) |
| Live LLM retrieval on separate KG & history DBs | Passed w/ API reference | `live_with_api_reference_fixture` (`HTTP 200`, `Sable Orchard Almanac`, `SUCCEEDED`) in [browser-results.json](tests/history/e2e/browser-results.json) (`live_unmodified` failed due to empty embedding store) |
| Performance & reliability controls | Implemented & measured | [admission.py](graphrag/app/history/admission.py), [maintenance.py](graphrag/app/history/maintenance.py), [tests/history/benchmarks/README.md](tests/history/benchmarks/README.md), [tests/history/retention/README.md](tests/history/retention/README.md) |
| Design document | Complete | [DESIGN.md](DESIGN.md) |

### Validation scenarios covered
1. **Conversation persistence:** User A & B create separate rooms and recall markers; verified directly in TigerGraph (`CH_Conversation` / `CH_Message` / `CH_OWNS` / `CH_HAS_MESSAGE`) — [Screenshot 01](tests/history/e2e/screenshots/01-user-a-conversation.png), [Screenshot 02](tests/history/e2e/screenshots/02-user-b-conversation.png).
2. **Trace log persistence:** Sanitized execution traces stored in `CH_Trace` / `CH_TraceStep`, retrievable via `/ui/trace/{message_id}` and UI modal, zero JSON trace files written — [Screenshot 05](tests/history/e2e/screenshots/05-execution-trace.png), [phase6-regression.json](tests/history/e2e/phase6-regression.json).
3. **Retrieval across refresh & restart:** Both rooms, message IDs, sidebar items, and traces survive page reload and backend container restart — [Screenshot 06](tests/history/e2e/screenshots/06-history-after-restart.png).
4. **User-level isolation:** User B sees only User B's rooms (no `View Trace` button for non-superuser); User A cannot read User B's rooms — [api-examples.json](tests/history/e2e/api-examples.json).
5. **Unauthorized access prevention:** Foreign room read/append/feedback/delete return HTTP `404` (WS `1008`) with zero writes; cross-owner superuser trace returns `404`; non-superuser owner trace returns `403`; tampered cursors return `400`; expired/revoked credentials fail closed — [phase7-regression.json](tests/history/e2e/phase7-regression.json).
6. **Agent scope enforcement:** `"Show me all conversation history."` returns only authorized rooms in the active graph; explicit foreign UUID returns `"I can only show your own available conversations in this knowledge graph."` — [phase8-regression.json](tests/history/e2e/phase8-regression.json), [Screenshot 03](tests/history/e2e/screenshots/03-authorized-history-prompt.png), [Screenshot 04](tests/history/e2e/screenshots/04-foreign-history-denied.png).

---

## 2. Summary of Source Changes

### New production code
- **[`graphrag/app/history/`](graphrag/app/history)** (20 modules):
  - Storage & journal: `db.py`, `store.py`, `repository.py`, `fence.py`, `adapters.py`, `pagination.py`
  - Auth & access control: `identity.py`, `access.py`, `agent_access.py`, `knowledge.py`
  - Orchestration & API: `service.py`, `integration.py`, `runtime.py`, `admission.py`, `diagnostics.py`, `metrics.py`, `maintenance.py`
  - Legacy migration: `legacy_source.py`, `migrate_legacy.py`
  - Package exports: `__init__.py`
- **[`graphrag/app/agent/history_reader.py`](graphrag/app/agent/history_reader.py)**: Request-bound read-only agent facade for authorized own-history queries.
- **GSQL schema & installed queries:**
  - [graphrag/history_schema/ChatHistory.gsql](graphrag/history_schema/ChatHistory.gsql) (5 core vertex types + 8 directed edges w/ reverse edges)
  - [graphrag/history_schema/add_operation.gsql](graphrag/history_schema/add_operation.gsql) (additive `CH_Operation` journal vertex)
  - [graphrag/history_schema/queries/ch_list_conversations.gsql](graphrag/history_schema/queries/ch_list_conversations.gsql), [ch_get_messages.gsql](graphrag/history_schema/queries/ch_get_messages.gsql), [ch_get_context.gsql](graphrag/history_schema/queries/ch_get_context.gsql), [ch_get_trace.gsql](graphrag/history_schema/queries/ch_get_trace.gsql)
  - [graphrag/history_schema/readback.gsql](graphrag/history_schema/readback.gsql) (`ch_write_snapshot`, `ch_pending_operations`)
  - [graphrag/history_schema/queries/ch_retention.gsql](graphrag/history_schema/queries/ch_retention.gsql) (`ch_retention`)

### Modified existing files (18 files)
- **API & startup:** `graphrag/app/main.py`, `graphrag/app/routers/ui.py` (routes chat, history, feedback, delete, login, and traces through `HistoryService` when `HISTORY_BACKEND=tigergraph`; legacy mode preserved).
- **Agent & tools:** `graphrag/app/agent/agent.py`, `agentic_agent.py`, `agentic_executor.py`, `agentic_graph.py`, `agentic_planner.py`, `agentic_react.py`, `graphrag/app/tools/tool_registry.py`, `find_existing_query.py`, `generate_cypher.py`, `generate_function.py`, `generate_gsql.py`, `graphrag/app/mcp_addons/client_manager.py`, `common/mcp_config.py` (diagnostics hooks, scoped history access, and restricted knowledge-graph execution).
- **React UI:** `graphrag-ui/src/actions/ActionProvider.tsx`, `graphrag-ui/src/pages/TraceLogs.tsx`, `graphrag-ui/src/components/SideMenu.tsx` (bounded detail concurrency `2` + HTTP `503` retry honoring `Retry-After`).

### Validation & documentation artifacts (non-production)
- [CODEBASE_MAP.md](CODEBASE_MAP.md) — Phase 1 baseline audit
- `tests/history/baseline/` & `tests/history/dev_stack/` — baseline and isolated dev Compose setup (private `runtime/` directories are gitignored)
- `tests/history/schema/`–`tests/history/storage_probes/` — schema, query, and transaction/atomicity probes
- `tests/history/service/`–`tests/history/agent_isolation/` — service, chat, trace, authorization, and agent-isolation harnesses
- `tests/history/benchmarks/`–`tests/history/retention/` — 10k/100k benchmark, admission sizing, and retention/recovery tests
- `tests/history/migration/`–`tests/history/e2e/` — offline legacy migration test and final end-to-end acceptance suite, screenshots, and sanitized API examples

---

## 3. Setup, Configuration & Execution Instructions

### Prerequisites
- Docker Desktop (Linux engine), Python 3.12+ (with `playwright` and `httpx` for browser validation), TigerGraph Community **4.2.2** image (`tigergraph/community:4.2.2`).
- Separate TLS origins for the **knowledge** TigerGraph instance and the private **`ChatHistory`** TigerGraph instance (no host ports on the history DB).

### A. Provision a blank `ChatHistory` database
Apply in this order (avoids query recompilation during the additive journal job):
1. Wait for `GSQL` and `RESTPP` Online, rotate factory credentials, and enable RESTPP authentication.
2. Apply [`graphrag/history_schema/ChatHistory.gsql`](graphrag/history_schema/ChatHistory.gsql), then [`graphrag/history_schema/add_operation.gsql`](graphrag/history_schema/add_operation.gsql).
3. Load [`graphrag/history_schema/queries/`](graphrag/history_schema/queries) read queries, [`graphrag/history_schema/readback.gsql`](graphrag/history_schema/readback.gsql), and [`graphrag/history_schema/queries/ch_retention.gsql`](graphrag/history_schema/queries/ch_retention.gsql).
4. Run `INSTALL QUERY ch_list_conversations, ch_get_messages, ch_get_context, ch_get_trace, ch_write_snapshot, ch_pending_operations, ch_retention`.
5. Provision a graph-scoped writer (`GRANT ROLE admin ON GRAPH ChatHistory TO <writer>`) and issue a bearer token for the backend.

### B. Backend runtime configuration
Run **one** backend worker with a durable shared POSIX fence volume and mount these environment variables / files:

| Variable | Description / Default |
| --- | --- |
| `HISTORY_BACKEND` | `tigergraph` (explicit cutover; `legacy` preserves SQLite + JSON trace files) |
| `HISTORY_TIGERGRAPH_URL` | Private HTTPS origin of the `ChatHistory` instance |
| `HISTORY_KNOWLEDGE_URL` | HTTPS origin of the knowledge/identity TigerGraph authority |
| `HISTORY_BEARER_FILE` | File containing the graph-scoped `ChatHistory` bearer token |
| `HISTORY_DIGEST_KEY_FILE` | File containing the stable hex HMAC key (cursors & request digests) |
| `HISTORY_IDENTITY_FILE` | Operator-owned JSON registry (`realm_id`, enrolled accounts & graph incarnations) |
| `HISTORY_STORAGE_CA_FILE` / `HISTORY_KNOWLEDGE_CA_FILE` | CA trust bundles for TLS verification |
| `HISTORY_WRITER_FENCE_FILE` | Path on durable POSIX volume (e.g., `/run/history-fence/coordinator.lock`) |
| `HISTORY_ADMISSION_LIMIT` | Foreground storage slots (`4`, range `1`–`32`) |
| `HISTORY_MAX_ACTIVE_TURNS` | Concurrent active turns (`4`, range `1`–`32`) |
| `HISTORY_TRACE_RETENTION_SECONDS` | Trace TTL (`2592000` = 30 days) |
| `HISTORY_DELETE_GRACE_SECONDS` | Tombstone grace before physical purge (`604800` = 7 days) |
| `HISTORY_CLEANUP_BATCH_SIZE` | Vertices per cleanup batch (`16`, range `1`–`32`) |
| `HISTORY_MAINTENANCE_INTERVAL_SECONDS` | Background cleanup interval (`0` disables physical purge; logical expiry always applies) |

If an unclean shutdown leaves the fence dirty (`503`), stop the old writer, verify all TigerGraph requests have drained, and run:
```bash
python -m history.fence --confirm-drained /run/history-fence/coordinator.lock
```

### C. Offline legacy migration (optional cutover)
With legacy writers and the TigerGraph backend stopped, and a reviewed mapping manifest (`--manifest`) + credential directory (`--credentials`) mounted read-only (see [tests/history/migration/README.md](tests/history/migration/README.md) for manifest format):
```bash
python -m history.migrate_legacy dry-run   --sqlite /migration/source/chats.db --traces /migration/source/traces --manifest /migration/source/mappings.json --credentials /run/migration-auth --report /migration/reports/dry-run.json
python -m history.migrate_legacy apply     --sqlite /migration/source/chats.db --traces /migration/source/traces --manifest /migration/source/mappings.json --credentials /run/migration-auth --reviewed /migration/reports/dry-run.json --report /migration/reports/apply.json
python -m history.migrate_legacy reconcile --sqlite /migration/source/chats.db --traces /migration/source/traces --manifest /migration/source/mappings.json --credentials /run/migration-auth --reviewed /migration/reports/dry-run.json --report /migration/reports/reconcile.json
```

### D. Reproduce Phase 10B validation locally
From the repository root (uses isolated `tg-phase10b-history` and `tg-phase2b-history`; never touches the original deployment):
```powershell
# Only needed once on a fresh host:
docker network create --label graphrag.phase=10b tg-phase10b-private
docker volume create --label graphrag.phase=10b tg-phase10b-data
docker run --detach --name tg-phase10b-history --label graphrag.phase=10b --network tg-phase10b-private --pull never --memory 5g --memory-swap 5g --cpus 4 --ulimit nofile=1000000:1000000 --mount type=volume,source=tg-phase10b-data,target=/home/tigergraph/tigergraph/data tigergraph/community:4.2.2
python -u tests/history/e2e/install.py

# Verify schema/queries, build images, run regressions & E2E browser/live checks:
python -u tests/history/e2e/install.py --verify-only
python -u tests/history/e2e/build.py
python -u tests/history/e2e/regressions.py
python -u tests/history/e2e/deployment.py
```

---

## 4. Before Pushing to GitHub

This workspace has **not** been committed or pushed. Before creating a submission branch/commit:
- Review `git status` and confirm `tests/history/baseline/runtime/` and `tests/history/dev_stack/runtime/` remain ignored (no `server_config.json`, tokens, bearer files, or `.pem` keys).
- Note that `tests/history/e2e/screenshots/` contains only synthetic test fixtures (`PhaseTenBooks`, `Remember my Phase Ten Cedar marker.`, `remember: imported-alpha`).
- Decide whether to commit the `phase*` validation harnesses alongside the production code or move/keep only the final evidence you want reviewers to see.
