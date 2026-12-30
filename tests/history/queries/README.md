# Phase 3A | ChatHistory read queries

The four installed queries target the disposable `ChatHistory` graph on `tg-phase2b-history`. They use the graph-local schema and the existing Phase 2B fixtures. [Schema design](../schema/design_notes.md) · [Installation and fixture baseline](../schema/README.md)

## Query contract

Call `POST /restpp/query/ChatHistory/<query>` on the private instance with a JSON object containing the named arguments and a backend-held bearer credential. Each query takes `principal_key` (verified principal UUID) and `graph_keys` (a JSON array of authorized graph-incarnation UUIDs). The backend derives both from current identity and graph grants. For a graph-selected operation, supply only that verified graph key. For routes without a graph argument, supply the caller's current permitted graph keys. An empty set grants no access. [Installed query argument format](https://www.tigergraph.com/docs/tigergraph-server/4.2/api/built-in-endpoints)

Phase 4 enabled the optional `read_committed` parameter by default on these same query bodies. Existing callers can omit it. [Backend integration](../service/README.md)

Read the single row in the engine's `results` array after checking its transport status and `error` flag. Projected vertex arrays have `v_id`, `v_type` and `attributes` wrappers. TigerGraph qualifies the projected keys, such as `Rows.conversation_id`. The adapter should strip those fixed projection prefixes. Context tuples are plain objects. `ok` can have an empty array. `not_found` covers missing, foreign, wrong-graph, deleted, and expired targets. `invalid_argument` covers page sizes outside 1–100 or a list cursor with only one component. `forbidden` is the trace role gate. `inconsistent_data` signals a detected membership mismatch while walking a message chain.

| Query | Additional parameters | Result and cursor | Traversal and cost |
| --- | --- | --- | --- |
| [`ch_list_conversations`](../../../graphrag/history_schema/queries/ch_list_conversations.gsql) | `page_size=25`, `before_updated_ms=0`, `before_id=""` | `conversations` summaries and `has_more`. Order is descending by activity milliseconds and then conversation UUID. For the next page, pass both fields from the final row. | Principal primary-ID lookup followed by that owner's `CH_OWNS` edges. Filter by scope, active state and cursor before ordering. Retrieve at most size + 1 candidates. Work still depends on the owner's outdegree and the engine's sort plan. |
| [`ch_get_messages`](../../../graphrag/history_schema/queries/ch_get_messages.gsql) | `conversation_id`, `page_size=25`, `before_id=""` | `messages`, `has_more` and `next_before_id`. Start with the latest page. Rows within a page are chronological. Pass the returned ID as an exclusive boundary to get the next older page. | Primary-ID lookup of the conversation and tail or cursor. Walk at most a page of `CH_PREVIOUS` edges plus a lookahead. Check each row's membership. With valid single-edge links, traversal is O(page size) apart from sorting the page. |
| [`ch_get_context`](../../../graphrag/history_schema/queries/ch_get_context.gsql) | `conversation_id`, `branch_message_id=""` | `pairs` in chronological order. Each has question/answer IDs, query and response text, and answer creation/update milliseconds. | Validate the tail or branch anchor by ID. Default follows `CH_PREVIOUS` across reconnect roots. Explicit branch follows `CH_REPLIES_TO` and stops at a root. Inspect at most 64 messages, return at most four pairs, and keep the newest qualifying answer per question. A complete pair has a same-conversation parent, matching turn key and a `SUCCEEDED` or imported `LEGACY` receipt. |
| [`ch_get_trace`](../../../graphrag/history_schema/queries/ch_get_trace.gsql) | `answer_message_id`, `trace_allowed=false`, `step_id=""`, `min_expiry_ms=0` | Arrays `trace`, `question`, `answer` with one entry each, plus `steps` ascending by ordinal. An optional step ID selects exactly one step in the authorized trace. | Resolve the answer by primary ID and follow its membership and `CH_ANSWER_TRACE`. Validate the trace's conversation, question link and answer parent. Require a terminal trace and a complete set of unique, in-range step ordinals. Inspect at most 128 linked steps and sort the bounded result. |

`ch_get_trace` uses the database clock and rounds its expiry cutoff up by at most one second. The optional trusted `min_expiry_ms` can only move that cutoff forward. It supports stricter retention and a reproducible boundary test. A slash in a step ID is sent as JSON text in the POST body. The query matches that ID within the authorized trace's bounded step set.

## Authorization and legacy API mapping

- Each query checks active conversation state, `owner_key`, the actual owner edge, a single owner, and authorized graph binding. Messages and traces are checked along their membership links and against scalar references. A cursor, branch anchor or step filter carries no authorization.
- Only a trusted backend should have the credentials to execute these queries. The trace role parameter is a backend assertion of the existing global-superuser policy. The application must verify the role, identity and current grants, keep the queries off client and agent entry points, and normalize the engine envelope. In particular, `to_vertex_set` may emit an outer warning for a missing ID. Forward the normalized application status and suppress raw engine diagnostics. [4.2 vertex lookup behavior](https://www.tigergraph.com/docs/gsql-ref/4.2/querying/func/vertex-methods)
- The existing public list and detail contracts return arrays. The adapter will need to map `display_title` to legacy `name`, preserve UUIDs and `user`/`system` roles, convert millisecond timestamps to RFC 3339, map an empty parent to null, and retain numeric feedback and fractional response seconds. Exclude internal request receipts and digests. Keep the array contract until consumers adopt pagination and full-list operations are accounted for.
- The existing trace route resolves by system message UUID. Rebuild its question and answer fields and `query_sources.agent_steps` from the protected result. The backend derives the outward username and performs the role gate. Convert the completion timestamp and keep the existing response and trace export shape. Authenticated denied targets map uniformly to HTTP 404 unless the trace role is missing, which maps to 403. [Legacy API review](../../../CODEBASE_MAP.md#9-browser-api-compatibility) · [Phase 2A API mapping](../schema/design_notes.md#api-compatibility-and-cost)
- List pages are a live view. Activity may move a conversation between requests. The future backend should bind opaque cursors to the verified owner, scope and sort keys, reauthorize every request and deduplicate by ID. The limits bound row counts. Stored-content byte limits, response budgets, read consistency with concurrent writers and model token limits remain integration work.

## Install on the disposable database

From PowerShell at the repository root, copy the definitions to the isolated container and open a shell there.

```powershell
docker exec tg-phase2b-history mkdir -p /tmp/phase3a
docker cp tests/history/queries/. tg-phase2b-history:/tmp/phase3a
docker exec -it tg-phase2b-history bash -i
```

```bash
pw=$(cat /tmp/phase2b-test-admin)
for file in /tmp/tests/history/queries/ch_*.gsql; do
  gsql -u tigergraph -p "$pw" -g ChatHistory "$file" || exit 1
done
gsql -u tigergraph -p "$pw" -g ChatHistory 'INSTALL QUERY ch_list_conversations, ch_get_messages, ch_get_context, ch_get_trace'
exit
```

## Verification

```powershell
python -u tests/history/queries/verify.py
python -u tests/history/queries/verify.py --boundaries
```

The first command uses only the existing two-owner data. The second also inserts temporary synthetic conversations and messages through the built-in fixture API, then removes their generated IDs and verifies cleanup. It does not install any write query. Immediate query reads could lag accepted fixture upserts, so the boundary test checks visibility before asserting order.

| Test | Result on Community 4.2.2 |
| --- | --- |
| Compilation and installation | All four queries installed. The installed test calls use JSON parameters over the private REST++ endpoint. |
| Query execution privileges | All four endpoints returned HTTP 403 for anonymous requests and for the authenticated no-grant fixture login. |
| Ownership and scope | Both owners retrieved their existing records. Cross-owner, wrong-graph, empty-scope and missing direct lookups returned `not_found` with no projected content. List returned empty for unrecognized principals or scopes with no matches. |
| Conversation ordering | Temporary listings sorted by activity, then UUID for equal timestamps. One-row pages traversed all three same-scope conversations without a repeated or skipped row. The union of two permitted graph keys also returned the additional authorized conversation. |
| Message order and cursors | User A returned sequences 3–4 followed by 1–2 in the next older page. The boundary was exclusive. An earliest-message boundary returned an empty page. Foreign and missing cursors were denied. |
| Context and branches | User A returned two chronological pairs across reconnect roots. Selecting the newest answer's reply branch returned only its own pair. Selecting its root question returned empty. User B returned one pair. |
| Context bounds | The temporary thread held six complete turns followed by 64 failed questions. The chronological lookup stopped before the older pairs and returned empty. Starting at the most recent complete answer returned exactly the latest four pairs on that branch. |
| Trace and step access | Both owners retrieved authorized traces. The role gate, foreign or missing answers, and foreign or missing step IDs produced no trace content. Returned steps were ordinal-sorted. A JSON parameter containing a slash selected exactly one step. Setting the expiry cutoff just below the stored expiry allowed the trace. Setting it to expiry denied it. |
| Input errors | Out-of-range page sizes and partial list cursors returned `invalid_argument` with empty results. |

The database tests pass trusted parameters directly. Route integration, caller verification, cursor signing, and application-level user isolation remain unverified.

The final read-only run matched stored vertex IDs to the original Phase 2B fixture sets for all five vertex types after cleanup.
