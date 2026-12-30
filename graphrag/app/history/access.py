"""HTTP boundary for the private history profile, before knowledge connections."""

from fastapi.responses import JSONResponse

from .identity import GRAPH, HISTORY_GRAPH


def private_graph(name):
    return isinstance(name, str) and name.casefold() == HISTORY_GRAPH.casefold()


def invalid_graph_target(name):
    return name is not None and name != "" and (
        not isinstance(name, str) or not GRAPH.fullmatch(name) or private_graph(name)
    )


def reject_request(request, path):
    """Return an early rejection, or let the existing router authorize the request."""
    def reject(status, reason):
        return JSONResponse({"detail": reason}, status_code=status, headers={"Cache-Control": "private, no-store"})

    if len(request.headers.getlist("authorization")) > 1:
        return reject(401, "Ambiguous authorization")
    if len(request.headers.getlist("idempotency-key")) > 1:
        return reject(400, "Ambiguous request identifier")
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}:
        return reject(403, "Use the same origin for GraphRAG requests")

    parts = path.strip("/").split("/")
    if parts[0] != "ui":
        # Generic graph routes use the first segment to open a database
        # connection in auth_middleware, before FastAPI route dependencies.
        if private_graph(parts[0]) or (len(parts) > 1 and not GRAPH.fullmatch(parts[0])):
            return reject(404, "Graph not found")
        return None

    graph = parts[2] if len(parts) > 2 and parts[1] == "image_vertex" else (
        parts[1] if len(parts) > 1 else "")
    if private_graph(graph) or any(invalid_graph_target(g) for g in request.query_params.getlist("graphname")):
        return reject(404, "Graph not found")

    # These settings select where caller credentials or conversation context
    # are sent. Only the deployment operator may choose those trust targets.
    if request.method == "POST" and (
        parts[1:3] in (["config", "db"], ["config", "llm"])
        or "mcp_servers" in parts[1:]
    ):
        return reject(403, "This setting is managed by the deployment operator")
    return None
