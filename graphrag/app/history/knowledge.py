"""Narrow the model-selected knowledge operations in the private profile."""
import ast
import os
import re

from .access import invalid_graph_target
from .agent_access import current


def private_mode():
    return os.getenv("HISTORY_BACKEND") == "tigergraph" or current() is not None


def valid_target(conn):
    graph = getattr(conn, "graphname", None)
    grant = current()
    return bool(graph and not invalid_graph_target(graph)
                and (grant is None or (not grant.history_only and graph == grant.graph)))


def vertex_name(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", value)
            and not value.lower().startswith("ch_") and not invalid_graph_target(value))


def knowledge_read(conn, call):
    """Interpret a tiny literal call grammar. No generated code or dynamic dispatch."""
    if not valid_target(conn) or not isinstance(call, str) or len(call) > 512:
        raise ValueError("Unavailable knowledge operation")
    try:
        expr = ast.parse(call.strip().removeprefix("conn."), mode="eval").body
    except (ValueError, SyntaxError):
        raise ValueError("Unavailable knowledge operation") from None
    if (not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Name)
            or expr.keywords or not 1 <= len(expr.args) <= 2
            or not all(isinstance(arg, ast.Constant) for arg in expr.args)):
        raise ValueError("Unavailable knowledge operation")
    kind = expr.args[0].value
    if not vertex_name(kind):
        raise ValueError("Unavailable knowledge operation")
    if len(expr.args) == 1:
        if expr.func.id == "getVertexCount":
            return conn.getVertexCount(kind)
        if expr.func.id == "getVertices":
            return conn.getVertices(kind, limit=10)
    elif expr.func.id == "getVerticesById":
        ident = expr.args[1].value
        if isinstance(ident, str) and re.fullmatch("[A-Za-z0-9_-]{1,128}", ident):
            return conn.getVerticesById(kind, [ident])
    raise ValueError("Unavailable knowledge operation")


def cypher_read(conn, text):
    # Translate only simple, bounded reads. Never send model text to the server.
    match = re.fullmatch(
        r"\s*MATCH\s*\((\w+)\s*:\s*(\w+)\)\s*RETURN\s+"
        r"(?:(count)\(\1\)|\1(?:\s+LIMIT\s+(10|[1-9]))?)\s*;?\s*", text, re.I | re.ASCII)
    if not match or not valid_target(conn) or not vertex_name(match[2]):
        raise ValueError("Unavailable knowledge operation")
    if match[3]:
        return [{"count": conn.getVertexCount(match[2])}]
    return conn.getVertices(match[2], limit=int(match[4] or 10))
