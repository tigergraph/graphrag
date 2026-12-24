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

"""Tools the Deep Agent can call.

Three families, built per request so each call runs as the logged-in user
(through that user's TigerGraph connection):

* GraphRAG tools — the existing retrievers and query generators: graph
  schema, natural-language graph query (generated pyTigerGraph call, with
  openCypher fallback), hybrid / similarity / contextual / community search.
* TigerGraph tools — direct, read-only pyTigerGraph calls: vertex and edge
  counts, vertex lookups, a vertex's edges, installed queries, and (when the
  deployment enables openCypher) a read-only openCypher query.
* MCP add-on tools — tools of the external MCP servers configured for the
  graph, filtered by each server's allowlist.

Every tool returns a JSON string the model reads, and records a trace entry
and the passages it retrieved in ``ToolEnv`` for the response.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

MAX_ROWS = 200
DEFAULT_ROWS = 20


# --------------------------------------------------------------------------
# Per-request environment
# --------------------------------------------------------------------------

@dataclass
class ToolEnv:
    """What the tools of one request operate on, and what they record."""

    graph_ctx: Any                      # tools.graphrag_tools.GraphRAGToolContext
    max_output_chars: int = 60000
    allow_installed_queries: bool = True
    installed_query_allowlist: List[str] = field(default_factory=lambda: ["*"])
    use_cypher: bool = False
    progress: Optional[Callable[[str], None]] = None
    trace: List[dict] = field(default_factory=list)
    retrieved: Dict[str, str] = field(default_factory=dict)   # passage id -> text
    # The user's question (with the recent turns it follows up on). Connector
    # guidance is chosen from it, not only from the narrower question a tool
    # call is given.
    user_question: str = ""
    # The user's current question alone, as asked.
    question: str = ""

    @property
    def conn(self):
        return self.graph_ctx.conn

    def emit(self, msg: str) -> None:
        if self.progress is not None:
            try:
                self.progress(msg)
            except Exception:
                pass


def _dump(payload: Any, limit: int) -> str:
    text = json.dumps(payload, default=str, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return (text[:limit]
            + f"... [truncated: {len(text) - limit} of {len(text)} characters left out; "
              "narrow the request (filters, smaller limit/top_k) to see the rest]")


def _cap_args(args: dict) -> dict:
    out = {}
    for k, v in (args or {}).items():
        s = v if isinstance(v, (int, float, bool)) or v is None else str(v)
        out[k] = s[:500] if isinstance(s, str) else s
    return out


# Characters of one tool's result kept in the trace, so View Trace shows
# what came back and not only the summary.
TRACE_RESULT_CHARS = 2000


def _trace_result(out: dict) -> Any:
    """What the tool returned, for the trace: the result, else the retrieved
    passages, else the errors. A value whose JSON is longer than
    TRACE_RESULT_CHARS is kept as that JSON, cut to length. None when the tool
    returned none of these (for example the schema)."""
    for key in ("result", "passages", "errors"):
        if key in out and out[key] is not None:
            value = out[key]
            break
    else:
        return None
    text = json.dumps(value, default=str, ensure_ascii=False)
    if len(text) <= TRACE_RESULT_CHARS:
        return value
    return text[:TRACE_RESULT_CHARS] + f"... [{len(text) - TRACE_RESULT_CHARS} more characters]"


def _run_tool(env: ToolEnv, name: str, label: str, args: dict, fn: Callable[[], dict]) -> str:
    """Run one tool body, record its trace entry, and return the model-facing
    JSON. A tool never raises to the agent: errors come back as text so the
    agent can change its approach."""
    env.emit(label)
    t0 = time.time()
    try:
        out = fn()
    except Exception as exc:
        logger.warning(f"deep_agent tool {name} failed: {exc}", exc_info=True)
        out = {"ok": False, "summary": f"{name} failed: {exc}"}
    entry = {
        "tool": name, "args": _cap_args(args), "ok": bool(out.get("ok")),
        "summary": out.get("summary", ""), "duration_s": round(time.time() - t0, 3),
    }
    for key in ("query", "attempts", "budget"):
        if out.get(key):
            entry[key] = out[key]
    result = _trace_result(out)
    if result is not None:
        entry["result"] = result
    env.trace.append(entry)
    model_view = {k: v for k, v in out.items() if k not in ("attempts", "budget")}
    return _dump(model_view, env.max_output_chars)


# --------------------------------------------------------------------------
# GraphRAG tools
# --------------------------------------------------------------------------

class _NoArgs(BaseModel):
    pass


class _GraphQuestion(BaseModel):
    question: str = Field(description="A standalone question about structured graph data "
                          "(counts, lookups by attribute or id, relationships, aggregations). "
                          "Resolve references like 'it' or 'that company' to full names first.")


class _SearchArgs(BaseModel):
    query: str = Field(description="Standalone search query. Quote exact labels, names, "
                       "years and units from the user's question.")
    top_k: Optional[int] = Field(default=None, description="Number of passages (default from "
                                 "the graph config). Use 10+ for tables, figures and comparisons.")


class _HybridArgs(_SearchArgs):
    num_hops: Optional[int] = Field(default=None, description="Graph-expansion hops from the "
                                    "matched passages (1-4). Raise to pull in related context.")


class _CommunityArgs(_SearchArgs):
    community_level: Optional[int] = Field(default=None, description="Community hierarchy level "
                                           "(1-5); higher levels are broader themes.")


class _RecordCommentsArgs(BaseModel):
    record_type: str = Field(description="Vertex type of the record, as the schema names it.")
    record_id: str = Field(description="The record's vertex id, as query_graph returned it.")
    max_comments: Optional[int] = Field(default=None, description="Most comments to return "
                                        "(default 200).")


def _passages(context: Any) -> Dict[str, str]:
    from common.utils.retrieval_stats import retrieved_entries
    result = context.get("result") if isinstance(context, dict) else None
    fr = result.get("final_retrieval") if isinstance(result, dict) else None
    if not isinstance(fr, dict):
        return {}
    return {str(k): str(v) for k, v in retrieved_entries(fr).items()}


def _search_output(env: ToolEnv, out: dict) -> dict:
    """Model view of a vector search: the passages by id, recorded for citations."""
    passages = _passages(out.get("context")) if out.get("ok") else {}
    for pid, text in passages.items():
        env.retrieved.setdefault(pid, text)
    view = {"ok": bool(out.get("ok")) and bool(passages), "summary": out.get("summary", "")}
    result = (out.get("context") or {}).get("result") if isinstance(out.get("context"), dict) else None
    match = result.get("keyword_match") if isinstance(result, dict) else None
    if match and match.get("absent_terms"):
        view["words_in_no_passage"] = match["absent_terms"]
    if match and match.get("missing_terms"):
        view["missing_terms"] = match["missing_terms"]
    if passages:
        view["passages"] = passages
    elif out.get("ok") and out.get("context") is not None:
        # A retriever result without a final_retrieval map: pass it through.
        view["ok"] = True
        view["result"] = out.get("context")
    return view


def _graphrag_tools(env: ToolEnv) -> List[BaseTool]:
    from tools import graphrag_tools as gt

    ctx = env.graph_ctx

    def get_graph_schema() -> str:
        def body():
            out = gt.get_schema(ctx)
            if not out.get("ok"):
                return out
            c = out["context"]
            return {"ok": True, "summary": out["summary"], "schema": c.get("schema_rep"),
                    "vertex_types": c.get("vertex_types"), "edge_types": c.get("edge_types")}
        return _run_tool(env, "get_graph_schema", "Reading the graph schema", {}, body)

    def query_graph(question: str) -> str:
        def body():
            from connectors.prompt_selection import user_question
            with user_question(env.user_question):
                out = gt.structural_retrieve(ctx, with_user_question(question, env.question))
            view = {"ok": bool(out.get("ok")), "summary": out.get("summary", "")}
            c = out.get("context")
            if isinstance(c, dict):
                view["result"] = c.get("result")
                if c.get("reasoning"):
                    view["reasoning"] = c.get("reasoning")
            for key in ("query", "attempts", "budget"):
                if out.get(key):
                    view[key] = out[key]
            return view
        return _run_tool(env, "query_graph", "Querying the knowledge graph",
                         {"question": question}, body)

    def hybrid_search(query: str, top_k: Optional[int] = None, num_hops: Optional[int] = None) -> str:
        return _run_tool(env, "hybrid_search", "Searching the documents",
                         {"query": query, "top_k": top_k, "num_hops": num_hops},
                         lambda: _search_output(env, gt.hybrid_search(
                             # keyword_search is a tool of its own here
                             ctx, query, top_k=top_k, num_hops=num_hops, keyword_matches=False)))

    def similarity_search(query: str, top_k: Optional[int] = None) -> str:
        return _run_tool(env, "similarity_search", "Searching the documents",
                         {"query": query, "top_k": top_k},
                         lambda: _search_output(env, gt.similarity_search(ctx, query, top_k=top_k)))

    def contextual_search(query: str, top_k: Optional[int] = None) -> str:
        return _run_tool(env, "contextual_search", "Searching the documents",
                         {"query": query, "top_k": top_k},
                         lambda: _search_output(env, gt.contextual_search(ctx, query, top_k=top_k)))

    def keyword_search(query: str, top_k: Optional[int] = None) -> str:
        return _run_tool(env, "keyword_search", "Searching the documents",
                         {"query": query, "top_k": top_k},
                         lambda: _search_output(env, gt.keyword_search(ctx, query, top_k=top_k)))

    def community_search(query: str, top_k: Optional[int] = None,
                         community_level: Optional[int] = None) -> str:
        return _run_tool(env, "community_search", "Searching community summaries",
                         {"query": query, "top_k": top_k, "community_level": community_level},
                         lambda: _search_output(env, gt.community_search(
                             ctx, query, top_k=top_k, community_level=community_level)))

    def record_comments(record_type: str, record_id: str, max_comments: Optional[int] = None) -> str:
        def body():
            out = gt.record_comments(ctx, record_type, record_id, max_comments=max_comments)
            view = {"ok": bool(out.get("ok")), "summary": out.get("summary", "")}
            if out.get("ok"):
                view["comments"] = out["context"]["comments"]
            return view
        return _run_tool(env, "record_comments", "Reading the comments",
                         {"record_type": record_type, "record_id": record_id,
                          "max_comments": max_comments}, body)

    tools = [
        StructuredTool.from_function(
            get_graph_schema, name="get_graph_schema", args_schema=_NoArgs,
            description="Return the knowledge graph schema: vertex types with attributes, "
                        "edge types with endpoints, and type descriptions. Read it before "
                        "structural queries, and to answer what the knowledge base contains."),
        StructuredTool.from_function(
            query_graph, name="query_graph", args_schema=_GraphQuestion,
            description="Answer a question from structured graph data: GraphRAG maps it to the "
                        "schema, generates a query and runs it. Best for counts, lookups, "
                        "relationships and aggregations over typed data. May return no rows "
                        "when the question does not map to the schema."),
        StructuredTool.from_function(
            hybrid_search, name="hybrid_search", args_schema=_HybridArgs,
            description="Vector + graph-expansion search over the ingested documents. The best "
                        "default for questions answered from document text."),
        StructuredTool.from_function(
            similarity_search, name="similarity_search", args_schema=_SearchArgs,
            description="Plain vector search over document passages. For direct lookups "
                        "answered by a single passage."),
        StructuredTool.from_function(
            contextual_search, name="contextual_search", args_schema=_SearchArgs,
            description="Vector search that also returns neighbouring passages of the same "
                        "document. Good for tables, lists and passages that need surrounding text."),
        StructuredTool.from_function(
            community_search, name="community_search", args_schema=_CommunityArgs,
            description="Search the summaries of entity communities. For broad, thematic or "
                        "'overall' questions about the whole corpus."),
    ]
    if gt.record_comments_available(ctx):
        tools.append(StructuredTool.from_function(
            record_comments, name="record_comments", args_schema=_RecordCommentsArgs,
            description="Read the comments of one ticket, issue or page with their text, "
                        "oldest first. Comment text is not in comment attributes, so use "
                        "this after query_graph found the record, when the answer depends "
                        "on what its comments say."))
    if keyword_search_enabled(env):
        tools.append(StructuredTool.from_function(
            keyword_search, name="keyword_search", args_schema=_SearchArgs,
            description="Keyword (BM25) search over document passages. Finds passages that "
                        "contain the exact names, terms, numbers or labels in the query, also "
                        "when their wording is not similar to the question."))
    return tools


def keyword_search_enabled(env: ToolEnv) -> bool:
    """Keyword search is offered only on graphs where it is turned on."""
    cfg = getattr(env.graph_ctx, "graphrag_cfg", None) or {}
    return bool(cfg.get("keyword_search", False))


# --------------------------------------------------------------------------
# TigerGraph tools (read-only pyTigerGraph)
# --------------------------------------------------------------------------

class _VertexCountArgs(BaseModel):
    vertex_type: str = Field(default="*", description="Vertex type, or '*' for all types.")
    where: str = Field(default="", description="Optional filter, e.g. 'age>30,name=\"Bob\"'. "
                       "Requires a single vertex_type.")


class _EdgeCountArgs(BaseModel):
    edge_type: str = Field(default="*", description="Edge type, or '*' for all types.")
    source_vertex_type: str = Field(default="", description="Optional source vertex type.")
    target_vertex_type: str = Field(default="", description="Optional target vertex type.")


class _GetVerticesArgs(BaseModel):
    vertex_type: str = Field(description="Vertex type.")
    where: str = Field(default="", description="Optional filter, e.g. 'age>30'.")
    select: str = Field(default="", description="Optional comma-separated attributes to return.")
    sort: str = Field(default="", description="Optional sort, e.g. '-age' for descending.")
    limit: int = Field(default=DEFAULT_ROWS, description=f"Max vertices (1-{MAX_ROWS}).")


class _VerticesByIdArgs(BaseModel):
    vertex_type: str = Field(description="Vertex type.")
    vertex_ids: List[str] = Field(description="Primary ids of the vertices.")


class _GetEdgesArgs(BaseModel):
    source_vertex_type: str = Field(description="Type of the source vertex.")
    source_vertex_id: str = Field(description="Primary id of the source vertex.")
    edge_type: str = Field(default="", description="Optional edge type.")
    target_vertex_type: str = Field(default="", description="Optional target vertex type "
                                    "(requires edge_type).")
    where: str = Field(default="", description="Optional edge attribute filter.")
    limit: int = Field(default=DEFAULT_ROWS, description=f"Max edges (1-{MAX_ROWS}).")


class _RunInstalledArgs(BaseModel):
    query_name: str = Field(description="Name of an installed query from list_installed_queries.")
    params: Dict[str, Any] = Field(default_factory=dict, description="Query parameters.")


class _CypherArgs(BaseModel):
    cypher: str = Field(description="A read-only openCypher query (MATCH ... RETURN ...) "
                        "using the exact type and attribute names of the schema. Add LIMIT.")


class _GsqlArgs(BaseModel):
    gsql: str = Field(description="Only the statements of a read-only GSQL query, as they go "
                      "inside the query's braces, with no header and no USE GRAPH, using the "
                      "exact type and attribute names of the schema. Compare with ==, and "
                      "compare text in lower case, e.g. lower(a.status) == \"done\". Keep "
                      "every filter the question names. To list what is linked across hops, "
                      "walk them in one path and collect rows in a SetAccum<STRING> in ACCUM. "
                      "PRINT the results, and add LIMIT when listing.")


def _limit(value) -> int:
    try:
        return max(1, min(int(value), MAX_ROWS))
    except (TypeError, ValueError):
        return DEFAULT_ROWS


# Installed queries GraphRAG itself uses to build and maintain the knowledge
# graph (some delete or rewrite data). The agent may never run them.
_GSQL_ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "common", "gsql")
_MUTATING_NAME = re.compile(r"(delete|remove|drop|clear|reset|update|upsert|insert|load|"
                            r"set_?epoch|processing|migrat|regenerat|init|create)", re.I)


def _internal_query_names() -> set:
    names = set()
    for root, _dirs, files in os.walk(_GSQL_ROOT):
        for f in files:
            if f.endswith(".gsql"):
                names.add(f[:-5].lower())
    return names


_INTERNAL_QUERIES = None


def query_is_runnable(name: str, allowlist: List[str]) -> bool:
    """Whether the agent may run the installed query ``name``: not one of
    GraphRAG's own maintenance queries, not named like a data change, and
    matching the configured allowlist."""
    global _INTERNAL_QUERIES
    if _INTERNAL_QUERIES is None:
        _INTERNAL_QUERIES = _internal_query_names()
    if not name or name.lower() in _INTERNAL_QUERIES or _MUTATING_NAME.search(name):
        return False
    return any(fnmatch.fnmatch(name, pat) for pat in (allowlist or []))


def _endpoint_reads_only(info) -> bool:
    """Whether TigerGraph reports an installed query's endpoint as read-only:
    ``graphUpdate`` false and nothing to create, update or delete. Missing
    information counts as a write, since a query's name says nothing about
    what it does."""
    if not isinstance(info, dict) or info.get("graphUpdate") is not False:
        return False
    return not any(info.get(k) for k in ("createDataList", "updateDataList", "deleteDataList"))


def _installed_queries(conn) -> List[str]:
    """Names of the read-only installed queries of the connection's graph,
    from its dynamic REST endpoints (``/query/<graph>/<name>``, in any key
    format). A query with any endpoint that may change data is left out."""
    endpoints = conn.getEndpoints(dynamic=True) or {}
    pattern = re.compile(r"/query/" + re.escape(str(conn.graphname)) + r"/([A-Za-z0-9_]+)")
    reads, writes = set(), set()
    for ep, info in (endpoints.items() if isinstance(endpoints, dict) else []):
        m = pattern.search(str(ep))
        if m:
            (reads if _endpoint_reads_only(info) else writes).add(m.group(1))
    return sorted(reads - writes)


# pyTigerGraph joins type names, ids and parameters into the REST URL as they
# are, so a value from the model must not be able to change the URL's path or
# add parameters: "../../query/<graph>/<name>" as a vertex type would run any
# installed query.
_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_FIELD_LIST = re.compile(r"-?[A-Za-z_][A-Za-z0-9_.]*(\s*,\s*-?[A-Za-z_][A-Za-z0-9_.]*)*")


def _type_arg(value: Optional[str], what: str, *, wildcard: bool = False,
              optional: bool = False) -> str:
    """A vertex or edge type name, checked; "*" when ``wildcard`` allows it."""
    v = (value or "").strip()
    if not v:
        if wildcard:
            return "*"
        if optional:
            return ""
        raise ValueError(f"{what} is required")
    if (wildcard and v == "*") or _TYPE_NAME.fullmatch(v):
        return v
    raise ValueError(f"{what} must be a type name from the schema, not {v!r}")


def _fields_arg(value: Optional[str], what: str) -> str:
    """A comma-separated attribute list for ``select`` or ``sort``."""
    v = (value or "").strip()
    if v and not _FIELD_LIST.fullmatch(v):
        raise ValueError(f"{what} must be a comma-separated list of attribute names")
    return v


def _filter_arg(value: Optional[str]) -> str:
    """A ``where`` filter: it becomes one URL parameter, so it may not hold
    characters that start or separate parameters."""
    v = (value or "").strip()
    if any(ch in v for ch in "?&#"):
        raise ValueError("where may not contain '?', '&' or '#'")
    return v


def _tigergraph_tools(env: ToolEnv) -> List[BaseTool]:
    conn = env.conn

    def get_vertex_count(vertex_type: str = "*", where: str = "") -> str:
        def body():
            res = conn.getVertexCount(_type_arg(vertex_type, "vertex_type", wildcard=True),
                                      where=_filter_arg(where))
            return {"ok": True, "summary": "vertex count", "result": res}
        return _run_tool(env, "get_vertex_count", "Counting vertices",
                         {"vertex_type": vertex_type, "where": where}, body)

    def get_edge_count(edge_type: str = "*", source_vertex_type: str = "",
                       target_vertex_type: str = "") -> str:
        def body():
            res = conn.getEdgeCount(
                _type_arg(edge_type, "edge_type", wildcard=True),
                sourceVertexType=_type_arg(source_vertex_type, "source_vertex_type", optional=True),
                targetVertexType=_type_arg(target_vertex_type, "target_vertex_type", optional=True))
            return {"ok": True, "summary": "edge count", "result": res}
        return _run_tool(env, "get_edge_count", "Counting edges",
                         {"edge_type": edge_type, "source_vertex_type": source_vertex_type,
                          "target_vertex_type": target_vertex_type}, body)

    def get_vertices(vertex_type: str, where: str = "", select: str = "", sort: str = "",
                     limit: int = DEFAULT_ROWS) -> str:
        def body():
            rows = conn.getVertices(_type_arg(vertex_type, "vertex_type"),
                                    select=_fields_arg(select, "select"),
                                    where=_filter_arg(where), limit=_limit(limit),
                                    sort=_fields_arg(sort, "sort"))
            return {"ok": bool(rows), "summary": f"{len(rows or [])} vertex(es)", "result": rows}
        return _run_tool(env, "get_vertices", "Looking up vertices",
                         {"vertex_type": vertex_type, "where": where, "select": select,
                          "sort": sort, "limit": limit}, body)

    def get_vertices_by_id(vertex_type: str, vertex_ids: List[str]) -> str:
        def body():
            rows = conn.getVerticesById(_type_arg(vertex_type, "vertex_type"),
                                        list(vertex_ids or [])[:MAX_ROWS])
            return {"ok": bool(rows), "summary": f"{len(rows or [])} vertex(es)", "result": rows}
        return _run_tool(env, "get_vertices_by_id", "Looking up vertices",
                         {"vertex_type": vertex_type, "vertex_ids": vertex_ids}, body)

    def get_edges(source_vertex_type: str, source_vertex_id: str, edge_type: str = "",
                  target_vertex_type: str = "", where: str = "", limit: int = DEFAULT_ROWS) -> str:
        def body():
            # getEdges puts the id into the path without escaping it.
            rows = conn.getEdges(_type_arg(source_vertex_type, "source_vertex_type"),
                                 quote(str(source_vertex_id), safe=""),
                                 edgeType=_type_arg(edge_type, "edge_type", optional=True),
                                 targetVertexType=_type_arg(target_vertex_type, "target_vertex_type",
                                                            optional=True),
                                 where=_filter_arg(where), limit=_limit(limit))
            return {"ok": bool(rows), "summary": f"{len(rows or [])} edge(s)", "result": rows}
        return _run_tool(env, "get_edges", "Following relationships",
                         {"source_vertex_type": source_vertex_type,
                          "source_vertex_id": source_vertex_id, "edge_type": edge_type,
                          "target_vertex_type": target_vertex_type, "where": where,
                          "limit": limit}, body)

    out: List[BaseTool] = [
        StructuredTool.from_function(
            get_vertex_count, name="get_vertex_count", args_schema=_VertexCountArgs,
            description="Count vertices in TigerGraph, per type or for one type with an "
                        "optional attribute filter. Exact, cheap; prefer it for 'how many'."),
        StructuredTool.from_function(
            get_edge_count, name="get_edge_count", args_schema=_EdgeCountArgs,
            description="Count edges in TigerGraph, per type or for one type, optionally "
                        "restricted to source/target vertex types."),
        StructuredTool.from_function(
            get_vertices, name="get_vertices", args_schema=_GetVerticesArgs,
            description="Fetch vertices of one type with optional filter, selected attributes, "
                        "sort and limit."),
        StructuredTool.from_function(
            get_vertices_by_id, name="get_vertices_by_id", args_schema=_VerticesByIdArgs,
            description="Fetch vertices of one type by primary id."),
        StructuredTool.from_function(
            get_edges, name="get_edges", args_schema=_GetEdgesArgs,
            description="Fetch the edges (relationships) of one vertex, optionally of one edge "
                        "type and target vertex type."),
    ]

    if env.allow_installed_queries:
        def list_installed_queries() -> str:
            def body():
                names = [n for n in _installed_queries(conn)
                         if query_is_runnable(n, env.installed_query_allowlist)]
                described = []
                try:
                    for d in (conn.getQueryDescription(names) if names else []) or []:
                        described.append({
                            "name": d.get("queryName"),
                            "description": d.get("description", ""),
                            "parameters": [{"name": p.get("paramName"),
                                            "description": p.get("description", "")}
                                           for p in d.get("parameters") or []],
                        })
                except Exception as exc:
                    logger.info(f"deep_agent: query descriptions unavailable ({exc})")
                    described = [{"name": n} for n in names]
                return {"ok": bool(described), "summary": f"{len(described)} installed query(ies)",
                        "queries": described}
            return _run_tool(env, "list_installed_queries", "Listing installed queries", {}, body)

        def run_installed_query(query_name: str, params: Optional[Dict[str, Any]] = None) -> str:
            def body():
                if (not query_is_runnable(query_name, env.installed_query_allowlist)
                        or query_name not in _installed_queries(conn)):
                    return {"ok": False, "summary": f"query {query_name!r} is not available to the agent"}
                res = conn.runInstalledQuery(query_name, params=params or {})
                return {"ok": True, "summary": f"ran {query_name}", "result": res,
                        "query": f"runInstalledQuery({query_name!r}, {json.dumps(params or {}, default=str)})"}
            return _run_tool(env, "run_installed_query", "Running an installed query",
                             {"query_name": query_name, "params": json.dumps(params or {}, default=str)},
                             body)

        out += [
            StructuredTool.from_function(
                list_installed_queries, name="list_installed_queries", args_schema=_NoArgs,
                description="List the installed (pre-written) GSQL queries of this graph with "
                            "their descriptions and parameters. Check it when a question looks "
                            "like an analytics task a query may already answer."),
            StructuredTool.from_function(
                run_installed_query, name="run_installed_query", args_schema=_RunInstalledArgs,
                description="Run one installed GSQL query listed by list_installed_queries."),
        ]

    if env.use_cypher:
        def run_cypher_query(cypher: str) -> str:
            from tools.generate_cypher import check_cypher, run_cypher, run_error_hints, strip_code_fence

            def body():
                q = strip_code_fence(cypher)
                errors = check_cypher(conn, q)
                if errors:
                    return {"ok": False, "summary": "the query was rejected", "errors": errors,
                            "query": q}
                try:
                    rows = run_cypher(conn, q)
                except Exception as exc:
                    return {"ok": False, "summary": f"the query failed: {str(exc)[:800]}",
                            "hints": run_error_hints(str(exc), q), "query": q}
                from common.utils.query_results import describe_rows, is_empty_result
                # The row count goes with the rows, so an answer that lists
                # them can state how many there are without counting.
                return {"ok": not is_empty_result(rows),
                        "summary": "no rows" if is_empty_result(rows)
                        else describe_rows("the query", rows),
                        "result": rows, "query": q}
            return _run_tool(env, "run_cypher_query", "Querying the knowledge graph",
                             {"cypher": cypher}, body)

        out.append(StructuredTool.from_function(
            run_cypher_query, name="run_cypher_query", args_schema=_CypherArgs,
            description="Run your own read-only openCypher query on TigerGraph. Read "
                        "get_graph_schema first. Queries that change data are rejected. "
                        "Use it when query_graph does not return what you need."))
    else:
        def run_gsql_query(gsql: str) -> str:
            from tools.generate_gsql import check_gsql, query_body, run_error_hints_gsql, run_gsql
            from tools.gsql_text import DEFAULT_QUERY_NAME, wrap_created

            def body():
                q = query_body(gsql)
                errors = check_gsql(conn, q)
                if errors:
                    return {"ok": False, "summary": "the query was rejected", "errors": errors,
                            "query": q}
                try:
                    rows = run_gsql(conn, q)
                except Exception as exc:
                    return {"ok": False, "summary": f"the query failed: {str(exc)[:800]}",
                            "hints": run_error_hints_gsql(str(exc), q), "query": q}
                from common.utils.query_results import is_empty_result
                empty = is_empty_result(rows)
                out = {"ok": not empty, "summary": "no rows" if empty else "rows returned",
                       "result": rows, "query": q}
                if not empty:
                    out["saveable_query"] = wrap_created(conn.graphname, DEFAULT_QUERY_NAME, q)
                return out
            return _run_tool(env, "run_gsql_query", "Querying the knowledge graph",
                             {"gsql": gsql}, body)

        out.append(StructuredTool.from_function(
            run_gsql_query, name="run_gsql_query", args_schema=_GsqlArgs,
            description="Run your own read-only GSQL query on TigerGraph and get its "
                        "printed results. Read get_graph_schema first. Send only the statements inside the query's "
                        "braces: the header is added. Queries that change data, write files "
                        "or loop long are rejected with the reason. Use it when query_graph "
                        "does not return what you need."))
    return out


# --------------------------------------------------------------------------
# MCP add-on tools
# --------------------------------------------------------------------------

def _safe_name(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "__", name)[:64]


def _mcp_tools(env: ToolEnv, external: Dict[str, Any],
               label: str = "Calling an external tool") -> List[BaseTool]:
    out = []
    for qualified, spec in (external or {}).items():
        if spec.fn is None:
            continue
        name = _safe_name(qualified)

        def _call(_spec=spec, _name=name, **kwargs) -> str:
            return _run_tool(env, _name, label, kwargs,
                             lambda: _spec.fn(env.graph_ctx, **kwargs))

        schema = dict(spec.args_schema_json or {"type": "object", "properties": {}})
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        out.append(StructuredTool(
            name=name, description=(spec.description or qualified)[:1024],
            args_schema=schema, func=_call,
        ))
    return out


# --------------------------------------------------------------------------
# Assembly
# --------------------------------------------------------------------------

GRAPHRAG_TOOL_NAMES = ("get_graph_schema", "query_graph", "hybrid_search", "similarity_search",
                       "contextual_search", "keyword_search", "community_search",
                       "record_comments")


def with_user_question(step_question: str, user_question: str) -> str:
    """The question query_graph generates its query from: the agent's own
    wording of the step plus the user's question it serves, so a condition
    the agent's wording dropped still reaches the query."""
    step_question = (step_question or "").strip()
    user_question = (user_question or "").strip()
    if not user_question or user_question.lower() in step_question.lower():
        return step_question
    return (f"{step_question}\n\nThis step is part of answering the user's question: "
            f"\"{user_question}\". Keep every condition of the user's question that "
            "applies to the records this step asks for, such as a record type, project, "
            "status, or date range. Do not add conditions about other records.")


def build_tools(env: ToolEnv, external_tools: Optional[Dict[str, Any]] = None,
                registered_queries: Optional[Dict[str, Any]] = None) -> Dict[str, List[BaseTool]]:
    """All tools of one request, grouped: ``graphrag``, ``tigergraph``,
    ``registered`` (installed GSQL queries registered as tools) and ``mcp``."""
    return {
        "graphrag": _graphrag_tools(env),
        "tigergraph": _tigergraph_tools(env),
        "registered": _mcp_tools(env, registered_queries or {}, "Running a registered query"),
        "mcp": _mcp_tools(env, external_tools or {}),
    }
