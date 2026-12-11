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

"""The generate, check and run loop shared by generated GSQL and openCypher,
and running one interpreted query with its own time limit."""

import copy
from typing import Callable, Optional

import requests

# Most runs of generated queries for one question (``cypher_max_attempts``).
QUERY_MAX_RUNS = 5
# Most generations checked per run allowed: a failed check costs a check, not a run.
CHECKS_PER_RUN = 2
# Time limit of one run, in milliseconds.
QUERY_TIMEOUT_MS = 30_000
# A query that timed out runs once more with this many times the limit.
TIMEOUT_RETRY_FACTOR = 3
# Generation stops when the same run error comes back this many times in a row.
SAME_RUN_ERROR_LIMIT = 2
# The reply that keeps an empty result.
NO_ROWS_EXPECTED = "NO_ROWS_EXPECTED"
EMPTY_FEEDBACK = ("Returned no rows. Check literal values, case, edge direction and dates. "
                  f"If no rows is a plausible answer, reply {NO_ROWS_EXPECTED}.")


def is_timeout(exc: BaseException) -> bool:
    """Whether ``exc`` means the query ran past its time limit: TigerGraph's
    REST-3000, or the HTTP read timeout that can fire first."""
    return (isinstance(exc, requests.exceptions.Timeout)
            or (getattr(exc, "code", None) == "REST-3000" and "timeout" in str(exc).lower()))


def _with_timeout(conn, timeout_ms: int):
    """A copy of the connection under ``conn`` whose requests carry
    ``timeout_ms`` as GSQL-TIMEOUT, or None when ``conn`` has no header to
    set. The shared connection is not changed, so parallel tool calls do
    not see each other's limit."""
    raw = getattr(conn, "_tg_connection", conn)
    header = getattr(raw, "responseConfigHeader", None)
    if not isinstance(header, dict) or not callable(getattr(type(raw), "_req", None)):
        return None
    current = header.get("GSQL-TIMEOUT")
    if current and str(current).isdigit() and int(current) > 0:
        timeout_ms = min(timeout_ms, int(current))
    tmp = copy.copy(raw)
    tmp.responseConfigHeader = {**header, "GSQL-TIMEOUT": str(timeout_ms)}
    # The proxy sets raw._req to its own method, which sends raw's header:
    # bind the class method to the copy instead, with the proxy's token rule.
    own_req = type(raw)._req.__get__(tmp)
    if getattr(conn, "auth_mode", "pwd") != "pwd":
        def token_req(method, url, authMode="token", *args, **kwargs):
            return own_req(method, url, "token", *args, **kwargs)
        tmp._req = token_req
    else:
        tmp._req = own_req
    return tmp


def run_interpreted(conn, text: str, timeout_ms: Optional[int] = None) -> list:
    """Run an interpreted query and return its result blocks. With
    ``timeout_ms``, the run stops at that limit, or at the connection's own
    limit when that is lower."""
    target = _with_timeout(conn, timeout_ms) if timeout_ms else None
    return (target or conn).runInterpretedQuery(text) or []


def _try(run, query, timeout_ms):
    try:
        return run(query, timeout_ms), None
    except Exception as exc:
        return None, exc


def generate_and_run(gen, question: str, check: Callable, run: Callable, *,
                     max_runs: int = QUERY_MAX_RUNS, attempts: Optional[list] = None,
                     stats: Optional[dict] = None,
                     run_error: Callable = lambda exc, query: str(exc)):
    """Generate a query for ``question``, check it, and run it.

    ``gen._run(question, history)`` writes a query; ``check(query)`` returns
    why it may not run ([] or None when it may); ``run(query, timeout_ms)``
    returns its result or raises; ``run_error(exc, query)`` is the message
    the generator sees for a failed run.

    Budgets: at most ``max_runs`` runs and ``CHECKS_PER_RUN`` times as many
    generations. A generation error or a failed check uses a check, not a
    run. A timed-out query runs once more with ``TIMEOUT_RETRY_FACTOR``
    times the limit; a second timeout stops. An empty result goes back to
    the generator once, which writes another query or replies
    ``NO_ROWS_EXPECTED`` to keep it. Generation also stops on a repeated
    query or on the same run error ``SAME_RUN_ERROR_LIMIT`` times in a row.

    Every attempt that did not return rows is appended to ``attempts`` as
    ``{query, error, outcome}``; ``stats`` gets the checks and runs used.
    Returns ``(query, result)`` for the query that ran (``result`` is None
    when it returned no rows), or ``(None, None)`` when no query ran.
    """
    from common.utils.query_results import is_empty_result

    attempts = [] if attempts is None else attempts
    stats = {} if stats is None else stats
    stats.update(checks=0, runs=0)
    max_runs = max(1, int(max_runs or QUERY_MAX_RUNS))
    checks_left, runs_left = CHECKS_PER_RUN * max_runs, max_runs
    history: list = []
    seen: set = set()
    empty = None
    last_error, same_errors = None, 0

    while checks_left and runs_left:
        checks_left -= 1
        stats["checks"] += 1
        n = stats["checks"]
        try:
            query = gen._run(question, history)
        except ValueError as exc:
            history.append(f"{n}: Error: {exc}\n")
            attempts.append({"error": str(exc)[:500]})
            continue
        if empty and query.strip() == NO_ROWS_EXPECTED:
            attempts.append({"query": empty[0], "outcome": "no rows, as the model expects"})
            return empty
        if query in seen:
            attempts.append({"query": query, "outcome": "repeated an earlier query; stopped"})
            break
        seen.add(query)
        errors = check(query)
        if errors:
            message = "\n".join(errors)
            history.append(f"{n}: {query}\n\tError: {message}\n")
            attempts.append({"query": query, "error": message[:500], "outcome": "failed check"})
            continue

        runs_left -= 1
        stats["runs"] += 1
        result, exc = _try(run, query, QUERY_TIMEOUT_MS)
        if exc is not None and is_timeout(exc):
            if not runs_left:
                attempts.append({"query": query, "error": str(exc)[:500],
                                 "outcome": "timed out; no runs left"})
                break
            runs_left -= 1
            stats["runs"] += 1
            result, exc = _try(run, query, QUERY_TIMEOUT_MS * TIMEOUT_RETRY_FACTOR)
            if exc is not None and is_timeout(exc):
                attempts.append({"query": query, "error": str(exc)[:500],
                                 "outcome": "timed out twice; stopped"})
                break
        if exc is not None:
            message = run_error(exc, query)
            history.append(f"{n}: {query}\n\tError: {message}\n")
            attempts.append({"query": query, "error": message[:500]})
            same_errors = same_errors + 1 if str(exc) == last_error else 1
            last_error = str(exc)
            if same_errors >= SAME_RUN_ERROR_LIMIT:
                attempts[-1]["outcome"] = f"same run error {same_errors} times in a row; stopped"
                break
            continue
        last_error, same_errors = None, 0

        if is_empty_result(result):
            if empty is None and runs_left:
                empty = (query, None)
                history.append(f"{n}: {query}\n\t{EMPTY_FEEDBACK}\n")
                attempts.append({"query": query, "outcome": "no rows; asked the model to check"})
                continue
            attempts.append({"query": query, "outcome": "no rows"})
            return query, None
        return query, result
    return empty or (None, None)
