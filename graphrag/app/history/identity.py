"""Fresh knowledge-graph authentication and operator-owned identity enrollment."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from .db import StorageError, private_client
from .store import HistoryError, Scope, uid

NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,127}")
GRAPH = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
HISTORY_GRAPH = "ChatHistory"
TOKEN = re.compile(r"[A-Za-z0-9._~-]{1,8192}")
USER_LINE = re.compile(r"^\s*(\*)?\s*-?\s*(?:Name|User Name|User)\s*:\s*([^\r\n]+?)\s*$",
                       re.IGNORECASE)


@dataclass(frozen=True)
class Principal:
    scope: Scope
    username: str
    trace_allowed: bool


@dataclass(frozen=True)
class VerifiedAccount:
    username: str
    principal_key: str
    trace_allowed: bool
    graphs: dict
    global_roles: list
    graph_roles: dict
    headers: dict = field(repr=False)


def unambiguous_json(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate key")
        result[name] = value
    return result


class IdentityRegistry:
    """The deployment operator controls enrollment, retirement and graph recreation."""

    def __init__(self, path, authority_origin):
        self.path = Path(path)
        self.origin = authority_origin.rstrip("/")
        self._realm = None
        self._principals = {}
        self._incarnations = {}

    def _load(self):
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ValueError("Registry is too large")
            data = json.loads(raw, object_pairs_hook=unambiguous_json)
            realm = uid(data["realm_id"])
            if self._realm is not None and realm != self._realm:
                raise ValueError("Unexpected identity realm change")
            if data["authority_origin"].rstrip("/") != self.origin:
                raise ValueError("Registry does not match configured authority")
            accounts, graphs = {}, {}
            principal_keys, generations, graph_keys = set(), set(), set()
            for account in data["accounts"]:
                name = account["username"]
                principal, generation = uid(account["principal_key"]), uid(account["generation_id"])
                if (not NAME.fullmatch(name) or name.startswith("__") or name in accounts
                        or principal in principal_keys or generation in generations
                        or type(account["active"]) is not bool):
                    raise ValueError("Ambiguous account enrollment")
                accounts[name] = account
                if self._principals.get(principal, generation) != generation:
                    raise ValueError("A replacement account needs a new principal")
                principal_keys.add(principal)
                generations.add(generation)
            for graph in data["graphs"]:
                name, graph_key = graph["name"], uid(graph["incarnation_id"])
                if (not GRAPH.fullmatch(name) or name in graphs or graph_key in graph_keys
                        or type(graph["active"]) is not bool):
                    raise ValueError("Ambiguous graph enrollment")
                graphs[name] = graph
                if self._incarnations.get(graph_key, name) != name:
                    raise ValueError("Graph incarnation was reassigned")
                graph_keys.add(graph_key)
            # Reloads are serialized by the history coordinator. Preserve old
            # bindings across temporary removal from the operator registry.
            self._realm = realm
            self._principals.update((a["principal_key"], a["generation_id"]) for a in accounts.values())
            self._incarnations.update((g["incarnation_id"], g["name"]) for g in graphs.values())
            return accounts, graphs
        except (OSError, ValueError, TypeError, KeyError, AttributeError, HistoryError):
            raise StorageError("History identity registry is unavailable or invalid") from None

    def validate(self):
        self._load()

    def resolve(self, username, graph_name):
        accounts, graphs = self._load()
        account, graph = accounts.get(username), graphs.get(graph_name)
        if not account or not account["active"]:
            raise HistoryError("unresolved_identity")
        if not graph or not graph["active"] or graph_name.casefold() == HISTORY_GRAPH.casefold():
            raise HistoryError("not_found")
        return Scope(account["principal_key"], graph["incarnation_id"], graph_name)

    def account(self, username):
        accounts, graphs = self._load()
        account = accounts.get(username)
        if not account or not account["active"]:
            raise HistoryError("unresolved_identity")
        return account["principal_key"], {
            name: graph["incarnation_id"] for name, graph in graphs.items() if graph["active"]
        }


class TigerGraphIdentityAuthority:
    def __init__(self, origin, registry, parse_roles, *, ca_file=None,
                 history_graph=HISTORY_GRAPH):
        self.client = private_client(origin, ca_file=ca_file)
        self.registry = registry
        self.parse_roles = parse_roles
        self.history_graph = history_graph

    def close(self):
        self.client.close()

    def _send(self, method, path, *, headers=None, graph_check=False, **options):
        try:
            # The pooled connection must never reuse another caller's cookies.
            with self.client.stream(method, path, headers={**(headers or {}), "Cookie": ""}, **options) as response:
                if response.status_code in {401, 403}:
                    raise HistoryError("not_found" if graph_check else "authentication_failed")
                if response.status_code != 200:
                    raise StorageError("Knowledge identity authority returned an unexpected status")
                raw = bytearray()
                for part in response.iter_bytes():
                    if len(raw) + len(part) > 2 * 1024 * 1024:
                        raise StorageError("Knowledge identity response exceeded its limit")
                    raw.extend(part)
                return bytes(raw)
        except httpx.RequestError:
            raise StorageError("Knowledge identity authority could not be reached") from None

    def _headers(self, authorization):
        if not isinstance(authorization, str) or len(authorization) > 12000:
            raise HistoryError("authentication_failed")
        flag, _, value = authorization.partition(" ")
        if flag.lower() == "bearer" and TOKEN.fullmatch(value):
            return {"Authorization": "Bearer " + value}, None
        if flag.lower() != "basic":
            raise HistoryError("authentication_failed")
        try:
            raw = base64.b64decode(value, validate=True).decode("utf-8")
            username, separator, password = raw.partition(":")
            if not separator or not password or any(ord(ch) < 32 for ch in raw):
                raise ValueError("Invalid Basic credentials")
        except (UnicodeError, ValueError):
            raise HistoryError("authentication_failed") from None
        if username == "__graphrag_token__" and TOKEN.fullmatch(password):
            return {"Authorization": "Bearer " + password}, None
        if username == "__GSQL__secret":
            minted = self._json(self._send("POST", "/gsql/v1/tokens",
                                          json={"secret": password, "lifetime": 60}))
            bearer = minted.get("token")
            if not isinstance(bearer, str) or not TOKEN.fullmatch(bearer):
                raise HistoryError("authentication_failed")
            return {"Authorization": "Bearer " + bearer}, None
        if not NAME.fullmatch(username) or username.startswith("__"):
            raise HistoryError("authentication_failed")
        return {"Authorization": "Basic " + value}, username

    @staticmethod
    def _json(raw, *, graph_check=False):
        try:
            value = json.loads(raw)
        except ValueError:
            raise StorageError("Knowledge identity response is malformed") from None
        if not isinstance(value, dict):
            raise StorageError("Knowledge identity response has an unexpected shape")
        if value.get("error") is not False:
            raise HistoryError("not_found" if graph_check else "authentication_failed")
        return value

    def authenticate(self, authorization):
        headers, asserted_name = self._headers(authorization)
        raw = self._send("POST", "/gsql/v1/statements",
                         headers={**headers, "Content-Type": "text/plain"}, content=b"SHOW USER")
        try:
            lines = raw.decode("utf-8").splitlines()
        except UnicodeError:
            raise StorageError("Knowledge identity response is malformed") from None
        matches = [(i, m) for i, line in enumerate(lines) if (m := USER_LINE.fullmatch(line))]
        current = [(i, m) for i, m in matches if m.group(1)]
        if len(matches) == 1 and not current:
            i, match = matches[0]
            lines[i] = "* - Name: " + match.group(2)
            current = matches
        if len(current) != 1:
            raise HistoryError("unresolved_identity")
        index, match = current[0]
        next_user = next((i for i, _ in matches if i > index), len(lines))
        if any(re.fullmatch(r"\s*-?\s*Disabled\s*:\s*true\s*", line, re.IGNORECASE)
               for line in lines[index + 1:next_user]):
            raise HistoryError("authentication_failed")
        expected_name = match.group(2)
        roles, graph_roles, username = self.parse_roles("\n".join(lines))
        if (username != expected_name or not NAME.fullmatch(username) or username.startswith("__")
                or asserted_name is not None and asserted_name != username):
            raise HistoryError("unresolved_identity")
        principal_key, graphs = self.registry.account(username)
        graphs = {name: key for name, key in graphs.items() if name.casefold() != self.history_graph.casefold()}
        return VerifiedAccount(username, principal_key, "superuser" in roles, graphs, roles, graph_roles, headers)

    def authorize_graph(self, account, graph_name):
        if not isinstance(graph_name, str) or not GRAPH.fullmatch(graph_name) or graph_name not in account.graphs:
            raise HistoryError("not_found")
        graph = self._json(self._send("GET", f"/gsql/v1/schema/graphs/{graph_name}",
                                      headers=account.headers, graph_check=True), graph_check=True)
        if not isinstance(graph.get("results"), dict) or graph["results"].get("GraphName") != graph_name:
            raise HistoryError("not_found")
        return Principal(Scope(account.principal_key, account.graphs[graph_name], graph_name),
                         account.username, account.trace_allowed)

    def resolve(self, authorization, graph_name):
        return self.authorize_graph(self.authenticate(authorization), graph_name)
