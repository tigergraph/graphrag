"""Install synthetic fixtures and verify the live Phase 2B schema.

Run on the Docker host from the repository root. Only the disposable
container name is accepted. Uses Docker exec since there are no host ports.
"""

import json
import re
import subprocess
from collections import defaultdict
from html import escape
from pathlib import Path
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

CONTAINER = "tg-phase2b-history"
DIRECTORY = Path(__file__).resolve().parent
DDL = DIRECTORY.parents[2] / "graphrag" / "history_schema" / "ChatHistory.gsql"
GSQL_SCHEMA = "/gsql/v1/schema/graphs/ChatHistory"
REST_GRAPH = "/restpp/graph/ChatHistory"


def inside(arguments, stdin=""):
    result = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, *arguments],
        input=stdin.encode(),
        capture_output=True,
        timeout=45,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Disposable container command failed ({arguments[0]})")
    return result.stdout.decode()


def request(path, *, basic="", bearer="", payload=None):
    config = [f'url = "http://127.0.0.1:14240{path}"']
    if basic:
        config.append("user = " + json.dumps(basic))
    if bearer:
        config.append('header = "Authorization: Bearer ' + bearer + '"')
    if payload is not None:
        config += ['header = "Content-Type: application/json"',
                   "data-binary = " + json.dumps(json.dumps(payload))]
    output = inside(
        ["curl", "--silent", "--show-error", "--max-time", "30",
         "--write-out", "\n%{http_code}", "--config", "-"],
        "\n".join(config) + "\n",
    )
    body, _, code = output.rpartition("\n")
    try:
        parsed = json.loads(body)
    except ValueError:
        parsed = {}
    return int(code), parsed


def accepted(name, status, body):
    if status != 200 or body.get("error") is not False:
        raise AssertionError(f"{name} failed (HTTP {status}, code {body.get('code')})")
    return body


def denied(name, status, body):
    if status not in (401, 403) or body.get("results"):
        raise AssertionError(f"{name} expected denial (HTTP {status}, code {body.get('code')})")
    print(f"{name}: HTTP {status}")


def token(basic):
    body = accepted("Token issuance", *request("/gsql/v1/tokens", basic=basic,
                                              payload={"lifetime": 900}))
    return body["token"]


def schema_checks(schema, gsql_listing):
    ddl = DDL.read_text(encoding="utf-8")
    expected_vertices = dict(re.findall(
        r"ADD VERTEX (CH_\w+)\s+\(([^)]+)\) WITH primary_id_as_attribute", ddl))
    assert len(expected_vertices) == 5
    expected_edges = re.findall(
        r'ADD DIRECTED EDGE (CH_\w+) \(FROM (CH_\w+), TO (CH_\w+)\)\s+'
        r'WITH REVERSE_EDGE="(CH_\w+)"', ddl)
    assert len(expected_edges) == 8
    catalog_vertices = {item["Name"]: item for item in schema["VertexTypes"]}
    assert catalog_vertices.keys() == expected_vertices.keys()
    count = 0
    for kind, definition in expected_vertices.items():
        fields = dict(re.findall(r"(\w+) (STRING|UINT|INT|DOUBLE|BOOL)", definition))
        identity = re.search(r"PRIMARY_ID (\w+) (\w+)", definition).groups()
        record = catalog_vertices[kind]
        assert record["IsLocal"] is True and record["PrimaryId"]["PrimaryIdAsAttribute"] is True, kind
        assert (record["PrimaryId"]["AttributeName"],
                record["PrimaryId"]["AttributeType"]["Name"]) == identity, kind
        attrs = {a["AttributeName"]: a["AttributeType"]["Name"] for a in record["Attributes"]}
        if identity[0] in attrs:
            assert attrs[identity[0]] == identity[1], kind
        else:
            attrs[identity[0]] = identity[1]
        assert attrs == fields, kind
        count += len(fields)

    catalog_edges = {item["Name"]: item for item in schema["EdgeTypes"]}
    listed_edges = {
        edge: (left, right, opposite)
        for edge, left, right, opposite in re.findall(
            r'^\s*- DIRECTED EDGE (CH_\w+)\(FROM (CH_\w+), TO (CH_\w+)\)'
            r' WITH REVERSE_EDGE="(CH_\w+)"', gsql_listing, re.MULTILINE)
    }
    assert len(catalog_edges) == 8 and len(listed_edges) == 16
    for name, source, target, reverse in expected_edges:
        record = catalog_edges[name]
        assert (record["FromVertexTypeName"], record["ToVertexTypeName"]) == (source, target)
        assert record["IsDirected"] is True and not record["Attributes"]
        assert record["Config"]["REVERSE_EDGE"] == reverse
        assert listed_edges[name] == (source, target, reverse)
        assert listed_edges[reverse] == (target, source, name)
    print(f"Live catalog: {len(catalog_vertices)} vertex types, {count} fields, "
          f"{len(expected_edges)} forward and {len(listed_edges) - len(expected_edges)} reverse types")
    return expected_edges


def fixture_id(name):
    return str(uuid5(NAMESPACE_URL, f"urn:graphrag:phase2b:{name}"))


def fixtures():
    vertices = defaultdict(dict)
    edges = []
    epoch = 1798444800000

    for user, turns in (("A", 2), ("B", 1)):
        principal, conv = (fixture_id(f"{user}/{item}") for item in ("owner", "conversation"))
        vertices["CH_User"][principal] = {"created_ms": epoch}
        edges.append(("CH_User", principal, "CH_OWNS", "CH_Conversation", conv))
        tail = ""
        for turn in range(1, turns + 1):
            trace, request_id, question, answer = (
                fixture_id(f"{user}/{turn}/{item}") for item in ("trace", "request", "question", "answer"))
            at = epoch + turn * 1000
            for role, ident, pos, parent in (
                ("user", question, turn * 2 - 1, ""), ("system", answer, turn * 2, question)
            ):
                vertices["CH_Message"][ident] = dict(
                    conversation_id=conv, parent_id=parent, sequence_no=pos, turn_key=trace,
                    request_digest="a" * 64 if role == "user" else "",
                    turn_state="SUCCEEDED" if role == "user" else "", role_name=role,
                    content_text=f"Synthetic {user} {role} {turn}", model_name="fixture",
                    created_ms=at + pos, updated_ms=at + pos, response_time_s=0.1 if parent else 0,
                    feedback_code=0, feedback_comment="", response_kind="message" if parent else "",
                    answer_flag=1 if parent else -1, sources_json="{}",
                )
                edges.append(("CH_Conversation", conv, "CH_HAS_MESSAGE", "CH_Message", ident))
                if parent:
                    edges.append(("CH_Message", ident, "CH_REPLIES_TO", "CH_Message", parent))
                if tail:
                    edges.append(("CH_Message", ident, "CH_PREVIOUS", "CH_Message", tail))
                tail = ident
            vertices["CH_Trace"][trace] = dict(
                conversation_id=conv, request_id=request_id, question_message_id=question,
                answer_message_id=answer, engine_name="classic", trace_state="SUCCEEDED",
                started_ms=at + turn * 2 - 1, finished_ms=at + turn * 2,
                expires_ms=at + turn * 2 + 30 * 86400000, latency_s=0.1, input_tokens=-1,
                output_tokens=-1, total_tokens=-1, error_code="", format_version=1,
                metadata_json="{}", kept_steps=2, omitted_steps=0, is_truncated=False,
            )
            edges += [("CH_Conversation", conv, "CH_HAS_TRACE", "CH_Trace", trace),
                      ("CH_Trace", trace, "CH_FOR_QUESTION", "CH_Message", question),
                      ("CH_Trace", trace, "CH_FOR_MESSAGE", "CH_Message", answer)]
            for n, node in enumerate(("entry", "generate_answer"), start=1):
                step = f"{trace}/{n}"
                vertices["CH_TraceStep"][step] = dict(
                    trace_id=trace, step_no=n, node_name=node, step_kind="fixture",
                    duration_s=0.05, input_json="null", output_json="null", usage_json="null",
                    is_truncated=False,
                )
                edges.append(("CH_Trace", trace, "CH_HAS_STEP", "CH_TraceStep", step))
        vertices["CH_Conversation"][conv] = dict(
            owner_key=principal, graph_key=fixture_id("graph-incarnation"), graph_name="FixtureKG",
            display_title=f"Synthetic conversation {user}", created_ms=epoch,
            updated_ms=vertices["CH_Message"][tail]["updated_ms"], deleted_ms=0,
            lifecycle_state="ACTIVE", revision_no=turns * 2, last_seq=turns * 2,
            tail_message_id=tail, active_trace_id="",
        )
    return vertices, edges


def verify_step_reverses(expected_outgoing):
    listing = inside(["bash", "-ic", "bash"], """gsql -u tigergraph \
-p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory 'INTERPRET QUERY () FOR GRAPH ChatHistory {
  ListAccum<STRING> @@links;
  steps = {CH_TraceStep.*};
  traces = SELECT t FROM steps:s -(CH_STEP_OF:e)-> CH_Trace:t
           ACCUM @@links += s.step_id + "|" + t.trace_id;
  PRINT @@links;
}'\n""")
    result = json.loads(listing)
    assert result["error"] is False
    links = result["results"][0]["@@links"]
    expected = {
        f"{ident}|{trace_id}"
        for (kind, ident), edges in expected_outgoing.items() if kind == "CH_TraceStep"
        for edge, _, trace_id in edges if edge == "CH_STEP_OF"
    }
    assert set(links) == expected and len(links) == len(expected)


def verify_fixtures(bearer, restricted_bearer, reverse_types):
    vertices, edges = fixtures()
    payload = {
        kind: {ident: {name: {"value": value} for name, value in attrs.items()}
               for ident, attrs in records.items()}
        for kind, records in vertices.items()
    }
    path = REST_GRAPH + "?vertex_must_exist=true"
    # Upsert vertices first so the subsequent edge batch can require both endpoints.
    accepted("Vertex fixture insert", *request(path, bearer=bearer, payload={"vertices": payload}))
    adjacency = {}
    expected_outgoing = defaultdict(set)
    for source, sid, edge, target, tid in edges:
        adjacency.setdefault(source, {}).setdefault(sid, {}).setdefault(
            edge, {}).setdefault(target, {})[tid] = {}
        expected_outgoing[source, sid].add((edge, target, tid))
        expected_outgoing[target, tid].add((reverse_types[edge], source, sid))
    accepted("Forward edge fixture insert", *request(path, bearer=bearer, payload={"edges": adjacency}))
    existing_user = fixture_id("A/owner")
    same_value_upsert = {"vertices": {"CH_User": {existing_user: payload["CH_User"][existing_user]}}}
    denied("Authenticated no-grant REST++ upsert",
           *request(REST_GRAPH, bearer=restricted_bearer, payload=same_value_upsert))
    verify_step_reverses(expected_outgoing)
    for kind, records in vertices.items():
        live = accepted(f"Read {kind}", *request(f"{REST_GRAPH}/vertices/{kind}", bearer=bearer))
        assert {r["v_id"] for r in live["results"]} == records.keys(), kind
        for record in live["results"]:
            ident = record["v_id"]
            attrs = record["attributes"]
            for name, expected in records[ident].items():
                assert attrs[name] == expected, (kind, name)
            identity = {"CH_User": "principal_key", "CH_Conversation": "conversation_id",
                        "CH_Message": "message_id", "CH_Trace": "trace_id", "CH_TraceStep": "step_id"}
            assert attrs[identity[kind]] == ident, kind
            if kind != "CH_TraceStep":
                outgoing = accepted(f"Read edges for {kind}", *request(
                    f"{REST_GRAPH}/edges/{kind}/{quote(ident, safe='')}", bearer=bearer))
                observed = {(r["e_type"], r["to_type"], r["to_id"]) for r in outgoing["results"]}
                assert observed == expected_outgoing[kind, ident], kind
        print(f"{kind}: {len(records)} complete records and exact outgoing relationships")
    print(f"Verified {len(edges)} forward and {len(edges)} server-created reverse instances")
    print("User A: 1 -> 2 -> 3 -> 4, positions 1 and 3 are roots. User B: 1 -> 2.")


def render_schema(schema, edges):
    types = {item["Name"]: item["PrimaryId"]["AttributeName"]
             for item in schema["VertexTypes"]}
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 960 670" role="img"'
        ' aria-labelledby="title desc">',
        '<title id="title">ChatHistory graph schema</title>',
        '<desc id="desc">Five vertex types joined by eight directed relationships. '
        'Each row shows the forward edge and its automatic reverse.</desc>',
        '<defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">'
        '<path d="M0 0 L8 4 L0 8 Z" fill="context-stroke"/></marker></defs>',
        '<rect width="960" height="670" fill="#f3f7fa"/>',
        '<g font-family="Segoe UI, sans-serif" fill="#163245">',
        '<text x="36" y="45" font-size="29" font-weight="700">ChatHistory schema</text>',
        '<text x="36" y="73" font-size="15">Live catalog · TigerGraph Community 4.2.2</text>',
        '<text x="36" y="108" font-size="14" font-weight="700">Source vertex</text>',
        '<text x="480" y="108" font-size="14" text-anchor="middle" font-weight="700">Directed edges</text>',
        '<text x="699" y="108" font-size="14" font-weight="700">Target vertex</text>',
    ]
    for index, (forward, source, target, reverse) in enumerate(edges):
        y = 122 + 64 * index
        for x, name in ((36, source), (699, target)):
            svg += [
                f'<rect x="{x}" y="{y}" width="225" height="54" rx="6" fill="#ffffff" stroke="#b1c3d1"/>',
                f'<text x="{x + 13}" y="{y + 22}" font-size="16" font-weight="700">{escape(name)}</text>',
                f'<text x="{x + 13}" y="{y + 42}" font-size="12">Primary ID · {escape(types[name])}</text>',
            ]
        for start, end, offset, label, color in (
            (274, 684, 22, forward, "#075c71"), (686, 276, 50, reverse, "#745187"),
        ):
            svg += [
                f'<path d="M{start} {y + offset} H{end}" stroke="{color}" '
                'stroke-width="1.5" marker-end="url(#arrow)"/>',
                f'<text x="480" y="{y + offset - 5}" font-size="12" text-anchor="middle" '
                f'fill="{color}">{escape(label)}</text>',
            ]
    svg.append("</g></svg>")
    (DIRECTORY / "live-schema.svg").write_text("\n".join(svg) + "\n", encoding="utf-8")


def main():
    # Conditions used by all requests are intentionally checked before any writes.
    instance = json.loads(subprocess.check_output(
        ["docker", "inspect", CONTAINER],
        text=True,
    ))[0]
    isolation = instance["HostConfig"]
    assert set(instance["NetworkSettings"]["Networks"]) == {"tg-phase2b-routed"}
    assert not isolation["PortBindings"]
    assert isolation["Memory"] == 8 * 1024**3
    admin = "tigergraph:" + inside(["cat", "/tmp/phase2b-test-admin"]).strip()
    status, catalog = request(GSQL_SCHEMA, basic=admin)
    schema = accepted("Authenticated schema", status, catalog)["results"]
    if isinstance(schema, list):
        schema = schema[0]
    gsql_listing = inside(["bash", "-ic", "bash"],
                          'gsql -u tigergraph -p "$(cat /tmp/phase2b-test-admin)" -g ChatHistory ls\n')
    edges = schema_checks(schema, gsql_listing)
    denied("Anonymous GSQL schema request", *request(GSQL_SCHEMA))
    denied("Factory GSQL credentials", *request(GSQL_SCHEMA, basic="tigergraph:tigergraph"))
    user_path = REST_GRAPH + "/vertices/CH_User"
    denied("Anonymous REST++ data request", *request(user_path))
    denied("Invalid bearer REST++ request", *request(user_path, bearer="invalid"))
    admin_token = token(admin)
    verifier = "phase2b_no_access:" + inside(["cat", "/tmp/phase2b-test-restricted"]).strip()
    verifier_token = token(verifier)
    denied("Authenticated no-grant REST++ request", *request(user_path, bearer=verifier_token))
    verify_fixtures(admin_token, verifier_token, {name: reverse for name, _, _, reverse in edges})
    (DIRECTORY / "live-schema.json").write_text(
        json.dumps(schema, indent=2) + "\n", encoding="utf-8")
    render_schema(schema, edges)


if __name__ == "__main__":
    main()
