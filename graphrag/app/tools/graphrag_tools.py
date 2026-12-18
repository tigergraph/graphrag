# Copyright (c) 2024-2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""GraphRAG tools for the agentic engine.

Thin wrappers that expose the existing chat-workflow capabilities —
structural query generation, the four unstructured retrievers, and
schema introspection — as uniform, agent-callable tools. Each returns a
plain dict ``{ok, summary, context, citations}`` that the executor lifts
into a ``StepResult``.

Retrieval parameters (`top_k`, `num_hops`, `community_level`, …) are
accepted per call and default to the graph's ``graphrag_config`` values,
clamped by ``tool_guards``. Execution runs through the per-user
``conn`` — the agent acts as the logged-in user.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from common.utils.query_results import describe_rows, is_empty_result
from tools.generate_cypher import CYPHER_MAX_ATTEMPTS, generate_and_run_cypher
from tools.generate_gsql import generate_and_run_gsql
from tools.gsql_text import DEFAULT_QUERY_NAME, wrap_created
from common.utils.retrieval_stats import describe_retrieval
from tools import tool_guards as guards
from tools.validation_utils import MapQuestionToSchemaException

logger = logging.getLogger(__name__)


@dataclass
class GraphRAGToolContext:
    """Per-request handles the GraphRAG tools operate against.

    Built once per question (mirrors what ``TigerGraphAgentGraph`` holds)
    and passed to every tool call so the tools stay stateless functions.
    """

    conn: Any                      # per-user TigerGraphConnection(Proxy)
    llm_provider: Any              # resolved chat LLM_Model
    embedding_model: Any
    embedding_store: Any
    mq2s: Any                      # MapQuestionToSchema instance
    gen_func: Any                  # GenerateFunction instance
    graphrag_cfg: dict
    cypher_gen: Optional[Any] = None     # GenerateCypher (when use_cypher)
    use_cypher: bool = False
    gsql_gen: Optional[Any] = None       # GenerateGSQL (when not use_cypher)
    conversation: Optional[list] = None
    progress: Optional[Callable[[str], None]] = None
    # External MCP-addon tools discovered for this request and the manager
    # that dispatches them. Populated by the agent setup; consumed by
    # ``tool_registry`` (catalog / run / lc_tools_spec). Empty when no
    # external MCP servers are configured for the graph.
    external_tools: Dict[str, Any] = field(default_factory=dict)
    mcp_manager: Optional[Any] = None
    user: Optional[str] = None       # logged-in user, for MCP per-call _meta

    def emit(self, msg: str) -> None:
        if self.progress is not None:
            try:
                self.progress(msg)
            except Exception:
                pass


def _ok(summary: str, context: Any, citations: Optional[list] = None) -> dict:
    return {"ok": True, "summary": summary, "context": context, "citations": citations or []}


def _empty(summary: str) -> dict:
    return {"ok": False, "summary": summary, "context": None, "citations": []}


# One empty-result check for the agentic and classic engines.
_result_is_empty = is_empty_result


# Longest error text kept for one query attempt in the trace.
_ATTEMPT_ERROR_CHARS = 500


def _attempt(query: str = "", error: str = "", outcome: str = "") -> dict:
    """One query attempt as shown in the trace."""
    entry = {}
    if query:
        entry["query"] = query
    if error:
        entry["error"] = str(error)[:_ATTEMPT_ERROR_CHARS]
    if outcome:
        entry["outcome"] = outcome
    return entry


def _with_queries(out: dict, query: str = "", attempts: Optional[list] = None,
                  budget: Optional[dict] = None) -> dict:
    """Add the query that produced the result, the attempts that did not,
    and the checks and runs used generating queries, to a tool output. The
    executor shows them in the trace."""
    if query:
        out["query"] = query
    if attempts:
        out["attempts"] = attempts
    if budget:
        out["budget"] = budget
    return out


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

def get_schema(ctx: GraphRAGToolContext) -> dict:
    """Return a compact, LLM-ready rendering of the live graph schema
    (vertex types + attributes, edge types + endpoints, domain
    definitions). Feeds the planner so it can decide which structural /
    unstructured steps a question needs.
    """
    ctx.emit("Reading the graph schema")
    from common.db.schema_utils import render_schema_rep
    try:
        rep = render_schema_rep(ctx.conn)
        schema_rep = rep.schema_rep
        try:
            from connectors.prompt_selection import schema_notes
            notes = schema_notes(rep.vertex_types)
        except Exception as exc:
            logger.warning(f"get_schema: connector field notes skipped: {exc}")
            notes = ""
        if notes:
            schema_rep = f"{schema_rep}\n\n{notes}"
        return _ok(
            f"schema v{rep.schema_version}: "
            f"{len(rep.vertex_types)} vertex / {len(rep.edge_types)} edge types",
            {
                "schema_rep": schema_rep,
                "vertex_types": rep.vertex_types,
                "edge_types": rep.edge_types,
                "schema_version": rep.schema_version,
            },
        )
    except Exception as exc:
        logger.warning(f"get_schema failed: {exc}")
        return _empty(f"schema unavailable: {exc}")


# --------------------------------------------------------------------------
# Structural retrieval (dynamic query generation, executed via conn)
# --------------------------------------------------------------------------

def structural_retrieve(ctx: GraphRAGToolContext, question: str) -> dict:
    """Answer a question against the structured graph by generating and
    executing a dynamic query. Maps the question to concrete schema
    elements, then generates a pyTigerGraph function call (or, when
    ``use_cypher``, an openCypher query, otherwise a GSQL query) and
    executes it through the
    per-user connection. Returns the structured rows.
    """
    ctx.emit("Mapping the question to the schema")
    try:
        mapping = ctx.mq2s._run(question, ctx.conversation)
    except MapQuestionToSchemaException as exc:
        return _empty(f"question does not map to the schema: {exc}")
    except Exception as exc:
        logger.warning(f"structural_retrieve mq2s failed: {exc}")
        return _empty(f"schema mapping failed: {exc}")

    ctx.emit("Generating a query to answer the question")
    attempts: list = []
    try:
        step = ctx.gen_func._run(
            question,
            mapping.target_vertex_types,
            mapping.target_vertex_attributes,
            mapping.target_vertex_ids,
            mapping.target_edge_types,
            mapping.target_edge_attributes,
        )
    except Exception as exc:
        logger.warning(f"structural_retrieve generate_function failed: {exc}")
        step = None
        attempts.append(_attempt(error=exc))

    result = step.get("result") if isinstance(step, dict) else None
    func_call = step.get("function_call", "") if isinstance(step, dict) else ""
    if not _result_is_empty(result):
        return _with_queries(_ok(describe_rows("structural query", result), step), func_call)
    if isinstance(step, dict):
        attempts.append(_attempt(func_call, step.get("error", ""),
                                 "" if step.get("error") else "no rows"))
    elif isinstance(step, Exception):
        # generate_function returns (rather than raises) some errors.
        attempts.append(_attempt(error=step))

    # Query fallback: openCypher when configured, GSQL otherwise.
    budget: dict = {}
    if ctx.use_cypher and ctx.cypher_gen is not None:
        cy = _cypher_retrieve(ctx, question, attempts, budget)
        if cy["ok"]:
            return _with_queries(cy, cy["context"].get("cypher", ""), attempts, budget)
    elif not ctx.use_cypher and getattr(ctx, "gsql_gen", None) is not None:
        gs = _gsql_retrieve(ctx, question, attempts, budget)
        if gs["ok"]:
            return _with_queries(gs, gs["context"].get("gsql", ""), attempts, budget)

    return _with_queries(_empty("structural query returned no rows"), attempts=attempts, budget=budget)


def _cypher_retrieve(ctx: GraphRAGToolContext, question: str, attempts: Optional[list] = None,
                     stats: Optional[dict] = None) -> dict:
    """Generate, check and run an openCypher query (see
    ``generate_and_run_cypher``). Attempts that do not produce rows are
    appended to ``attempts``; ``stats`` gets the checks and runs used."""
    attempts = [] if attempts is None else attempts
    ctx.emit("Generating a graph query")
    max_attempts = (getattr(ctx, "graphrag_cfg", None) or {}).get("cypher_max_attempts", CYPHER_MAX_ATTEMPTS)
    cypher, first = generate_and_run_cypher(ctx.cypher_gen, ctx.conn, question, max_attempts, attempts, stats)
    if cypher is None:
        return _empty("graph query returned no rows after retries")
    if first is None:
        return _empty("graph query returned no rows")
    return _ok(
        describe_rows("graph query", first),
        {"result": first, "cypher": cypher,
         "reasoning": f"The following openCypher query was executed:\n{cypher}"},
    )


def _gsql_retrieve(ctx: GraphRAGToolContext, question: str, attempts: Optional[list] = None,
                   stats: Optional[dict] = None) -> dict:
    """Generate, check and run a read-only GSQL query (see
    ``generate_and_run_gsql``). Attempts that do not produce rows are
    appended to ``attempts``; ``stats`` gets the checks and runs used."""
    attempts = [] if attempts is None else attempts
    ctx.emit("Generating a graph query")
    max_attempts = (getattr(ctx, "graphrag_cfg", None) or {}).get("cypher_max_attempts", CYPHER_MAX_ATTEMPTS)
    body, result = generate_and_run_gsql(ctx.gsql_gen, ctx.conn, question, max_attempts, attempts, stats)
    if body is None:
        return _empty("graph query returned no rows after retries")
    if result is None:
        return _empty("graph query returned no rows")
    return _ok(
        describe_rows("graph query", result),
        {"result": result, "gsql": body,
         "reasoning": "The following GSQL query was executed:\n"
                      + wrap_created(ctx.conn.graphname, DEFAULT_QUERY_NAME, body)},
    )


# --------------------------------------------------------------------------
# Unstructured retrieval (agent-tunable params, clamped by tool_guards)
# --------------------------------------------------------------------------

def hybrid_search(
    ctx: GraphRAGToolContext,
    question: str,
    top_k: Optional[int] = None,
    num_hops: Optional[int] = None,
    chunk_only: Optional[bool] = None,
    similarity_threshold: Optional[float] = None,
    max_results: Optional[int] = None,
    keyword_matches: bool = True,
) -> dict:
    """Hybrid vector + graph-expansion search over document chunks.
    Good for questions needing supporting passages plus related context.
    ``keyword_matches`` adds strong keyword matches when keyword search is on
    for the graph; a caller with its own keyword search turns it off.
    """
    from supportai.retrievers import HybridRetriever
    cfg = ctx.graphrag_cfg
    ctx.emit("Running hybrid search")
    retriever = HybridRetriever(
        ctx.embedding_model, ctx.embedding_store, ctx.llm_provider, ctx.conn
    )
    step = retriever.search(
        question,
        indices=["DocumentChunk"],
        top_k=guards.clamp_top_k(top_k, cfg.get("top_k", 5)),
        num_seen_min=cfg.get("num_seen_min", 2),
        num_hops=guards.clamp_num_hops(num_hops, cfg.get("num_hops", 2)),
        chunk_only=cfg.get("chunk_only", True) if chunk_only is None else chunk_only,
        doc_only=cfg.get("doc_only", False),
        max_results=max_results or 0,  # 0 -> retriever resolves from graphrag_config
        keyword_matches=keyword_matches,
    )
    return _unstructured_result("GraphRAG_Hybrid_Vector_Search", step)


def similarity_search(
    ctx: GraphRAGToolContext, question: str, top_k: Optional[int] = None
) -> dict:
    """Point vector-similarity search over document chunks. Best for
    direct lookups where the answer is in one passage.
    """
    from supportai.retrievers import SimilarityRetriever
    ctx.emit("Running similarity search")
    retriever = SimilarityRetriever(
        ctx.embedding_model, ctx.embedding_store, ctx.llm_provider, ctx.conn
    )
    step = retriever.search(
        question, index="DocumentChunk",
        top_k=guards.clamp_top_k(top_k, ctx.graphrag_cfg.get("top_k", 5)),
    )
    return _unstructured_result("Content_Similarity_Vector_Search", step)


def contextual_search(
    ctx: GraphRAGToolContext, question: str, top_k: Optional[int] = None
) -> dict:
    """Sibling/contextual search — retrieves matching chunks plus their
    sibling chunks from the same document for surrounding context.
    """
    from supportai.retrievers import SiblingRetriever
    ctx.emit("Running contextual search")
    retriever = SiblingRetriever(
        ctx.embedding_model, ctx.embedding_store, ctx.llm_provider, ctx.conn
    )
    step = retriever.search(
        question, index="DocumentChunk",
        top_k=guards.clamp_top_k(top_k, ctx.graphrag_cfg.get("top_k", 5)),
    )
    return _unstructured_result("Chunk_Sibling_Vector_Search", step)


def keyword_search(
    ctx: GraphRAGToolContext, question: str, top_k: Optional[int] = None
) -> dict:
    """BM25 keyword search over document chunks. Finds passages that contain
    the exact words, names, numbers or labels in ``question``, also when the
    passage is not similar in meaning.
    """
    from supportai.keyword_index import chunk_texts, keyword_match
    ctx.emit("Running keyword search")
    k = guards.clamp_top_k(top_k, ctx.graphrag_cfg.get("top_k", 5))
    match = keyword_match(ctx.conn, question, k)
    matches = match.chunks if match else []
    texts = chunk_texts(ctx.conn, [cid for cid, _ in matches])
    retrieved = {cid: [texts[cid]] for cid, _ in matches if cid in texts}
    result = {"final_retrieval": retrieved, "scores": {cid: round(s, 3) for cid, s in matches}}
    if match is not None:
        result["keyword_match"] = describe_keyword_match(match)
        logger.info(
            "keyword match: strength=%s coverage=%.3f union=%.3f ratio=%.3f terms=%d k=%d",
            match.strength, match.coverage, match.union_coverage,
            match.top_score_ratio, match.query_terms, k,
        )
    out = _unstructured_result("BM25_Keyword_Search", [result])
    if match is not None and result["keyword_match"]["text"]:
        out["summary"] = f"{out.get('summary', '')}. {result['keyword_match']['text']}".lstrip(". ")
    return out


def describe_keyword_match(match) -> dict:
    """What the model sees about keyword results: the query words that no
    passage of the graph holds, which can show that a quoted name or error is
    not covered, and the words the returned passages lack, which tell what to
    search for next. The match strength is only logged and used by hybrid
    search."""
    absent = match.absent_terms[:8]
    missing = [t for t in match.missing_terms if t not in match.absent_terms][:8]
    corrections = list(getattr(match, "corrections", None) or [])[:8]
    parts = []
    if corrections:
        parts.append("Searched for " + ", ".join(f"'{new}' instead of '{old}'" for old, new in corrections)
                     + ", because no passage contains the query word")
    if absent:
        parts.append(f"No passage in the knowledge graph contains these query words: {', '.join(absent)}")
    if missing:
        parts.append(f"The returned passages do not contain these query words: {', '.join(missing)}")
    return {"absent_terms": absent, "missing_terms": missing,
            "corrections": [{"query_word": o, "searched": n} for o, n in corrections],
            "text": ". ".join(parts)}


def community_search(
    ctx: GraphRAGToolContext,
    question: str,
    top_k: Optional[int] = None,
    community_level: Optional[int] = None,
    with_chunk: Optional[bool] = None,
    max_results: Optional[int] = None,
) -> dict:
    """Community-summary search — retrieves thematic community summaries
    (and optionally their chunks). Best for broad / aggregative questions.
    """
    from supportai.retrievers import CommunityRetriever
    cfg = ctx.graphrag_cfg
    ctx.emit("Running community search")
    retriever = CommunityRetriever(
        ctx.embedding_model, ctx.embedding_store, ctx.llm_provider, ctx.conn
    )
    step = retriever.search(
        question,
        community_level=guards.clamp_community_level(community_level, cfg.get("community_level", 2)),
        top_k=guards.clamp_top_k(top_k, cfg.get("top_k", 5)),
        with_chunk=cfg.get("with_chunk", True) if with_chunk is None else with_chunk,
        max_results=max_results or 0,  # 0 -> retriever resolves from config / top_k*2 floor
    )
    return _unstructured_result("GraphRAG_Community_Vector_Search", step)


# --------------------------------------------------------------------------
# Connector records
# --------------------------------------------------------------------------

RECORD_COMMENTS_QUERY = "record_comments"
COMMENT_EDGE = "HAS_COMMENT"
_MAX_COMMENTS = 1000


def record_comments_available(ctx: GraphRAGToolContext) -> bool:
    """True when the graph holds connector records with comments (the
    HAS_COMMENT edge exists). Checked once per request."""
    cached = getattr(ctx, "_record_comments_available", None)
    if cached is None:
        try:
            cached = COMMENT_EDGE in set(ctx.conn.getEdgeTypes() or [])
        except Exception:
            cached = False
        try:
            setattr(ctx, "_record_comments_available", cached)
        except Exception:
            pass
    return bool(cached)


def record_comments(ctx: GraphRAGToolContext, record_type: str, record_id: str,
                    max_comments: Optional[int] = None) -> dict:
    """The comments of one connector record (a ticket, an issue, a page) with
    their text, oldest first. A comment's text is stored only in its chunks,
    so a structured query sees the comment but not what it says."""
    record_type = (record_type or "").strip()
    record_id = (record_id or "").strip()
    if not record_type or not record_id:
        return _empty("record_comments needs the record's vertex type and vertex id.")
    limit = max(1, min(int(max_comments or 200), _MAX_COMMENTS))
    ctx.emit("Reading the comments")
    try:
        result = ctx.conn.runInstalledQuery(
            RECORD_COMMENTS_QUERY, {"record": (record_id, record_type), "max_comments": limit}
        )
    except Exception as exc:
        logger.warning(f"record_comments failed for {record_type} {record_id}: {exc}")
        return _empty(f"Could not read the comments of {record_type} {record_id}: {str(exc)[:300]}")
    rows = []
    for block in result or []:
        if isinstance(block, dict):
            rows.extend(block.get("comments") or [])
    comments = []
    for row in rows:
        attributes = dict(row.get("attributes") or {})
        parts = attributes.pop("@parts", None) or []
        attributes = {key: value for key, value in attributes.items() if not key.startswith("@")}
        text = "\n".join(
            str(part.get("text") or "")
            for part in sorted(parts, key=lambda part: part.get("idx") or 0)
        ).strip()
        comments.append({"id": row.get("v_id"), "type": row.get("v_type"), **attributes, "text": text})
    comments.sort(key=lambda comment: (str(comment.get("created") or ""), str(comment.get("id") or "")))
    if not comments:
        return _empty(f"{record_type} {record_id} has no comments in the graph.")
    return _ok(
        f"{len(comments)} comment(s) of {record_type} {record_id}.",
        {"record": {"type": record_type, "id": record_id}, "comments": comments},
    )


def _unstructured_result(query_name: str, step) -> dict:
    result = step[0] if isinstance(step, (list, tuple)) and step else step
    retrieved = result.get("final_retrieval") if isinstance(result, dict) else None
    if _result_is_empty(result) or retrieved == {}:
        return _empty(f"{query_name} returned no chunks")
    if not isinstance(retrieved, dict):
        return _ok(f"{query_name} returned results",
                   {"function_call": query_name, "result": result})
    # Count and size what the answer will see, as in the retrieval log line;
    # non-chunk entries (entity text, community summaries, whole documents)
    # are reported separately.
    summary = describe_retrieval(query_name, retrieved, verb="returned")
    return _ok(summary, {"function_call": query_name, "result": result})


# --------------------------------------------------------------------------
# Combine
# --------------------------------------------------------------------------

def combine_context(ctx: GraphRAGToolContext, parts: list[dict]) -> dict:
    """Normalize, dedupe, and order a set of step contexts into a single
    context block for the synthesizer. ``parts`` is a list of the
    ``context`` payloads from prior structural / unstructured steps.
    """
    structural, unstructured = [], []
    for p in parts or []:
        if not p:
            continue
        if "function_call" in p and "Vector_Search" in str(p.get("function_call", "")):
            unstructured.append(p)
        else:
            structural.append(p)
    return _ok(
        f"combined {len(structural)} structural + {len(unstructured)} unstructured context(s)",
        {"structural": structural, "unstructured": unstructured},
    )
