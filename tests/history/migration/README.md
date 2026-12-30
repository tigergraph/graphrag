# Phase 10A Legacy History Migration

The offline command imports reviewed legacy history into the private ChatHistory graph using the existing writer fence and staged operation journal. It uses the Phase 4 persistent authenticated TLS transport and the Phase 3A message and trace queries. Production cutover is an operator procedure. Phase 10A validation uses generated history on the disposable TigerGraph Community 4.2.2 instance.

## Source and mapping

The Go chat-history service uses GORM with SQLite. A conversation stores its UUID, legacy owner name, title and timestamps. A message stores its UUID, conversation UUID, optional parent UUID, role, model, content, timestamps, response time and feedback. The database has no knowledge-graph binding or immutable legacy owner ID. A legacy execution file is named for its answer UUID. The old cleanup uses file modification time plus 30 days. [SQLite models](../../../chat-history/structs/structs.go) | [Legacy trace writer and cleanup](../../../graphrag/app/routers/ui.py)

Provide a private JSON manifest in this shape. Identifiers shown here are examples.

```json
{
  "snapshot_id": "34791ee9-6fda-4cee-abd5-c54114d4d873",
  "captured_at": "2026-12-30T03:00:00Z",
  "owners": {
    "legacy_alice": {
      "account": "alice",
      "principal_key": "7296edd5-e697-46d3-9d83-4d9aea05d312",
      "evidence": "Archived account enrollment record M-42"
    }
  },
  "conversations": {
    "4f4f7030-bb61-4f9a-a0e5-79166dc461bb": {
      "owner": "legacy_alice",
      "graph": "SupportGraph",
      "graph_key": "070dda42-6a8b-4033-90e0-5edc9dd69743",
      "evidence": "Immutable conversation-to-graph export M-43"
    }
  }
}
```

The operator verifies historical ownership, any rename or account recreation, and the original graph incarnation from independent records. The evidence fields record that provenance for review. The utility checks that each resulting account and graph are current. It authenticates the named account with the trusted knowledge authority, checks its enrolled principal UUID, verifies live graph access under that credential, and checks the enrolled graph incarnation UUID. Mapping review repeats for each conversation immediately before mutation and before resuming a prepared import. Missing, unverifiable or mismatched bindings are quarantined. The evidence references require human review because the old SQLite database cannot establish historical provenance. [Mapping and scope verification](../../../graphrag/app/history/migrate_legacy.py) | [Identity authority](../../../graphrag/app/history/identity.py)

The separate credential directory contains one private `<account>.auth` file for each mapped account. Its single line is a current `Basic <value>` for that named account or an issued `Bearer <token>`. Prefer existing short-lived tokens. Keep credentials out of the manifest, reports, shell history and version control. Use restrictive permissions and a read-only mount. The storage bearer, digest key and CA files still come from the existing history runtime configuration.

## Projection and quarantine

| Source feature | TigerGraph projection |
| --- | --- |
| Conversation and message UUIDs | Use the UUIDs as primary IDs. Record the verified owner and graph incarnation on every conversation. Preserve titles of active conversations. The legacy GORM integer IDs serve as timestamp tie-breakers and have no target equivalent. |
| Message order and branches | Sort by full UTC creation timestamp and legacy integer row ID. Generate one-based sequences and chronological `CH_PREVIOUS` edges. Preserve explicit `CH_REPLIES_TO` parents and verify they occur earlier in the same conversation with the expected user/system roles. Allow multiple user roots and branching replies. |
| Attributes | Preserve model, content, feedback code and comment, response time, and creation/edit times at the graph's millisecond precision. Interpret legacy timestamps without offsets as UTC. Use the deployed schema's empty and numeric sentinels for absent values. |
| Deleted rooms | Import the verified tombstone with its original deletion time. Omit its title and descendants. Quarantine partially deleted active rooms to avoid reviving old messages or changing their parent chain. |
| Execution traces | Match by filename, answer UUID, conversation UUID, legacy owner and the SQLite question and answer. Associate one trace with the question's deterministic turn ID and answer. Keep the absolute modification-time deadline plus 30 days. Skip files already expired at capture. The original JSON timestamp supplies finish time. The linked question time supplies start time because the file has no separate start timestamp. |
| Trace steps | Keep allowlisted node, tool and event labels, bounded numeric durations and token counts, and original order among retained events. Record retained and omitted counts and truncation. Derive slash-containing step IDs from the trace ID and ordinals. Diagnostic prompts, SQL, intermediate reasoning, raw inputs and outputs, and raw error strings have no persistence path. The existing authorized trace response can reconstruct the question and answer from the ordinary stored messages. |
| Invalid or ambiguous source | A conversation-level error excludes the entire room. The report identifies rejected orphan messages and trace files separately. A trace-only error leaves eligible messages importable. If multiple validated trace files belong to alternative answers to one question, quarantine those traces because the approved graph has a single trace edge per question. |
| Collisions | Duplicate source UUIDs and existing target UUIDs or receipts outside the approved replay are quarantined. Operations never replace a target vertex from an unrelated write. |

Reports expose safe UUIDs, SQLite row IDs, counts and reason codes. They can still identify records and belong in restricted operator storage. The source and reports remain offline artifacts. TigerGraph owns the published history and import receipts. [Source parser and projection](../../../graphrag/app/history/legacy_source.py)

## Offline operation

1. Quiesce the legacy writers and trace cleanup so one capture identifies a consistent final source. Take a verified SQLite backup using its backup mechanism or a cleanly closed copy that includes all committed WAL content. Copy the trace directory while preserving the original modification times. Capture the manifest and UTC timestamp together. Retain a verified immutable backup of the original SQLite and traces. Protect the snapshot as conversation data. The command refuses a SQLite source with a WAL, shared-memory or rollback journal sidecar.
2. Quiesce the TigerGraph GraphRAG history backend, coordinated readers and maintenance. Verify previously admitted requests have drained. Back up the target ChatHistory graph, including preexisting data and operation receipts, and record the corresponding identity registry and deployment configuration. Preserve the digest key, secrets and CA files through the existing secret backup process. Use the existing shared fence volume, private storage and knowledge origins, registry and credentials. Run a single trusted Linux container with the same runtime settings, `HISTORY_BACKEND=tigergraph` and the POSIX fence. Mount the immutable exports read-only and keep reports in a separate writable directory.
3. Run dry-run first. It checks the SQLite snapshot, provenance mappings, archive, target primary IDs and receipts without writing TigerGraph history. It produces a seal bound to the source, archive inventory, mappings, selected projections, quarantine results and target storage origin. Review every quarantine and record disposition before applying. Correcting a manifest or replacing an input requires a new dry-run. Keep the same snapshot ID, source bytes and original trace mtimes when resuming an approved import.
4. Apply the reviewed report. Each conversation reserves a deterministic `IMPORT` operation, materializes while the room is `WRITING`, independently verifies vertices and both edge directions, then publishes `ACTIVE` or `DELETED`. The final receipt clears the staged payload. Unexpired trace visibility is verified through the normal protected query. A rerun of the same approved snapshot reuses committed receipts and validates committed data. Independent reconciliation compares exact projected attributes, edge sets, containment, receipts and the normal paginated message order.
5. If the importer fails with a prepared operation, keep the application offline. Confirm that the previous process has stopped and its TigerGraph requests have drained. Then acknowledge the fence with `python -m history.fence --confirm-drained /run/history-fence/coordinator.lock` and rerun the approved `apply`. The importer verifies the prepared operation against its reviewed plan and fresh permissions. Ordinary application startup rejects pending imports. A read-only command that encounters a pending import leaves the fence dirty, so acknowledge the completed drain again before the reviewed resume. Investigate unknown or conflicting pending operations before proceeding.
6. Run `reconcile` and verify the counts, tombstones and quarantines against the approved report. Check the migrated rows with authenticated owner and non-owner read requests before accepting new traffic. Once those checks pass, start the single fenced backend with `HISTORY_BACKEND=tigergraph`, keeping the old source frozen. Re-enable maintenance after reconciliation. Synthetic smoke turns belong on the private test instance.

Use these commands inside the trusted container with its normal history environment and files already mounted.

```bash
python -m history.migrate_legacy dry-run \
  --sqlite /migration/source/chats.db --traces /migration/source/traces \
  --manifest /migration/source/mappings.json --credentials /run/migration-auth \
  --report /migration/reports/dry-run.json

python -m history.migrate_legacy apply \
  --sqlite /migration/source/chats.db --traces /migration/source/traces \
  --manifest /migration/source/mappings.json --credentials /run/migration-auth \
  --reviewed /migration/reports/dry-run.json --report /migration/reports/apply.json

python -m history.migrate_legacy reconcile \
  --sqlite /migration/source/chats.db --traces /migration/source/traces \
  --manifest /migration/source/mappings.json --credentials /run/migration-auth \
  --reviewed /migration/reports/dry-run.json --report /migration/reports/reconcile.json
```

Every report filename must be new. An interrupted command can leave an empty report. The command exits nonzero when it cannot complete its mode. A successful dry-run or apply can include reviewed quarantines.

## Rollback

Before reopening traffic, an operator can abandon the cutover, keep the legacy source frozen while checking for target activity, and restore the pre-import TigerGraph backup if needed. Reopening legacy service requires an explicit decision after confirming there have been no application writes on the TigerGraph backend. Keep the original legacy backup and the import reports.

After GraphRAG accepts TigerGraph writes, keep the TigerGraph backend selected. Stop new admissions, preserve the current graph and journal, confirm the writer is drained, then recover or restore a consistent TigerGraph backup under the existing fence. Capture and reconcile any commits newer than that backup before accepting traffic. Moving new TigerGraph history back to legacy storage requires a separate, approved data reconciliation and cutover. The migration utility has no reverse sync or fallback path.

## Limits and changed files

- One conversation fits one staged operation, with up to 158 message/trace/step vertices plus the conversation and owner. The existing roughly 1 MiB plan ceiling also applies. The importer quarantines any room that exceeds either budget. The offline scan retains reviewed plans in memory. Measure representative export sizes before production scheduling.
- Missing historical owner or graph evidence cannot be inferred from live permissions. Invalid archive timestamps, incomplete exports and ambiguous traces require operator disposition. A trace can age out after capture, in which case normal retention still hides it at its original deadline. Reconcile before serving traffic or running physical cleanup because later legitimate activity can change exact attributes and relationships.
- `migrate_legacy.py` implements the operator entry point, target checks, approval, journal reuse and independent reconciliation. `legacy_source.py` reads and projects frozen exports. `store.py` admits explicit imported IDs through the existing staged path and rejects unattended import recovery. `runtime.py` lets the offline entry point acquire the same fence without automatic recovery. Phase 10A adds no schema, frontend changes or public routes.
- `run_validation.py` builds the fork image and validates the synthetic import. `route_probe.py` constructs all fixture data. Both use the existing private validation harness.

## Validation results

The runner built `graphrag-fork/graphrag:phase10a-b4bda957a812-eb752908da1a` from the working tree and used only generated SQLite rows and trace files on `tg-phase2b-history`. It exercised the CLI, the private TLS transport, installed GSQL queries and the actual GraphRAG HTTP routes. [Machine-readable results](results.json) | [Synthetic validation probe](route_probe.py)

| Check | Observed result |
| --- | --- |
| Dry-run and quarantine | Approved two active conversations and one tombstone, with seven messages, two traces and four steps. Quarantined 11 entries. Eight conversations had missing or stale mappings, invalid or foreign parents, duplicate message IDs or a target collision. One standalone message had no conversation. One trace had an inconsistent owner and one had already expired. A tampered approval seal was rejected. |
| Interrupted publication | TigerGraph accepted two message vertices before the simulated lost acknowledgement. The conversation remained `WRITING`, with no materialized edges, and its normal message query returned `not_found`. One separate conversation already had a committed receipt. Normal startup recovery rejected the prepared import. |
| Restart and replay | A replacement process reverified the approved plan and resumed the prepared operation. The remaining conversation was imported. Independent reconciliation matched all three conversations. A repeat apply replayed three receipts and inserted zero conversations. |
| Authorization and agent use | Two authenticated owners read their imported conversations. Both cross-owner HTTP requests returned 404, including the request from the synthetic superuser. A protected trace was visible to its owning superuser. Another owner's trace returned 404, and an ordinary owner received 403 for their own protected trace. The actual Classic history tool returned each owner's own history and denied the exact foreign UUID. A deterministic chat follow-up recalled the imported turn through normal context loading. |
| Sanitization and retention | The raw synthetic secret canary was absent from the staged plan, stored diagnostics and endpoint response. Step order and the original expiry were verified. The expired fixture's trace was unavailable while its message remained. |
| Isolation | Both copied SQLite fixture hashes and the isolated legacy service SQLite hash were unchanged. The test made zero legacy trace files. Container IDs and start times matched for the original deployment containers monitored by the harness. |

The restart fault was injected after the real TigerGraph request returned. Host loss while a database request is still executing remains subject to the existing drain and fencing procedure. The agent fixture exercised the real Classic history tool without a live provider. Production backup restoration and real-data migration were outside this validation.

Repeat the synthetic validation from the workspace with the disposable history instance available.

```powershell
python -u tests/history/migration/run_validation.py
```
