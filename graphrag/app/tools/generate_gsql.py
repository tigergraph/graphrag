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

import logging
import re
from typing import Iterable
from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import PromptTemplate
from langchain_core.tools import BaseTool
from langchain_core.language_models.llms import LLM
from common.metrics.tg_proxy import TigerGraphConnectionProxy
from common.db.connections import get_schema_ver
from common.db.schema_utils import render_schema_rep
from common.logs.logwriter import LogWriter
from common.logs.log import req_id_cv
from tools.generate_cypher import strip_code_fence
from tools.gsql_safety import write_check
from tools.gsql_text import body_line, wrap_interpreted

logger = logging.getLogger(__name__)

# Rows of each result list passed to the model; the total count goes with them.
GSQL_MAX_ROWS = 20
# Time limit of one generated query run, in milliseconds.
GSQL_TIMEOUT_MS = 30_000
# Generation stops when the same run error repeats this often.
SAME_RUN_ERROR_LIMIT = 3

_LINE_IN_ERROR = re.compile(r"\bline (\d+)")

# Hints for run errors, as (error pattern, query pattern, hint). Added only for
# mistakes seen in test and eval runs.
_RUN_HINTS: tuple = ()


_HEADER = re.compile(r"^\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:DISTRIBUTED\s+)?|INTERPRET\s+)QUERY\b[^{]*\{",
                     re.I)
_USE_GRAPH = re.compile(r"^\s*USE\s+GRAPH\s+\w+\s*;?\s*\n?", re.I)


def query_body(text: str) -> str:
    """The query body in a model reply: without a code fence, a
    ``USE GRAPH`` line or a query header the model wrote anyway. A body
    that still holds anything else is left as it is for the write check to
    refuse."""
    body = strip_code_fence((text or "").replace("\r\n", "\n"))
    body = _USE_GRAPH.sub("", body, count=1)
    header = _HEADER.match(body)
    if header and body.rstrip().endswith("}"):
        body = body[header.end():body.rstrip().rfind("}")]
    return body.strip()


def run_error_hints_gsql(error: str, body: str) -> list:
    """Hints for a run error of ``body``: the construct that likely caused it
    and how to write it instead."""
    query = re.sub(r'"[^"\n]*"', '""', body or "")
    return [hint for err_pattern, query_pattern, hint in _RUN_HINTS
            if err_pattern.search(error) and query_pattern.search(query)]


def _body_lines(message: str) -> str:
    """A TigerGraph error message with its line numbers counted in the body."""
    return _LINE_IN_ERROR.sub(lambda m: f"line {body_line(int(m.group(1)))}", message)


def check_gsql(conn, body: str):
    """Why ``body`` may not run, as readable lines.

    Runs the write check first, then TigerGraph's query check (TigerGraph 4.0
    and later). Returns [] for a query that may run, the reasons or errors
    otherwise, or None when TigerGraph's check is not available (the body
    passed the write check, so the caller runs it to find out).
    """
    refused = write_check(body)
    if refused:
        return [f"Refused: {reason}." for reason in refused]
    try:
        result = conn.checkQuerySemantic(wrap_interpreted(conn.graphname, body))
    except ValueError as exc:
        return [str(exc)]
    except Exception as exc:
        logger.info(f"generate_gsql: query check unavailable ({exc}); running the query instead")
        return None
    if not isinstance(result, dict):
        return None
    errors = []
    for err in result.get("errors") or []:
        line = body_line(err.get("line"))
        where = f"line {line}, column {err.get('charpositioninline')}: " if line else ""
        errors.append(where + str(err.get("msg", "")).strip())
    return errors


def _capped(block):
    """A result block with each list cut to ``GSQL_MAX_ROWS`` rows and the
    total count of a cut list kept beside it."""
    if not isinstance(block, dict):
        return block
    out = {}
    for key, value in block.items():
        if isinstance(value, list) and len(value) > GSQL_MAX_ROWS:
            out[key] = value[:GSQL_MAX_ROWS]
            out[f"{key}_total_rows"] = len(value)
        else:
            out[key] = value
    return out


def run_gsql(conn, body: str) -> dict:
    """Run ``body`` as an interpreted query on the graph of ``conn`` and
    return its printed results as one block, each list cut to
    ``GSQL_MAX_ROWS`` rows. Raises the connection's exception with
    TigerGraph's message when the query fails."""
    raw = getattr(conn, "_tg_connection", conn)
    saved = getattr(raw, "responseConfigHeader", None)
    if isinstance(saved, dict):
        current = saved.get("GSQL-TIMEOUT")
        limit = GSQL_TIMEOUT_MS
        if current and str(current).isdigit():
            limit = min(limit, int(current))
        raw.responseConfigHeader = {**saved, "GSQL-TIMEOUT": str(limit)}
    try:
        blocks = conn.runInterpretedQuery(wrap_interpreted(conn.graphname, body)) or []
    finally:
        if isinstance(saved, dict):
            raw.responseConfigHeader = saved
    merged: dict = {}
    for block in blocks:
        if isinstance(block, dict):
            merged.update(_capped(block))
    return merged


def generate_and_run_gsql(gsql_gen, conn, question: str, max_attempts: int = 10,
                          attempts=None):
    """Generate a GSQL query body for ``question``, check it, and run it.

    A body that fails the write check or TigerGraph's check is not run: the
    errors go back to the generator for the next attempt. Stops at
    ``max_attempts``, or early when the generator repeats a body it already
    wrote or TigerGraph returns the same run error ``SAME_RUN_ERROR_LIMIT``
    times in a row. Every attempt that did not return rows is appended to
    ``attempts`` as ``{query, error, outcome}``.

    Returns ``(body, result)`` for the body that ran (``result`` is None when
    it returned no rows), or ``(None, None)`` when no body ran successfully.
    """
    from common.utils.query_results import is_empty_result

    attempts = [] if attempts is None else attempts
    history: list = []
    seen: set = set()
    last_run_error, same_run_errors = None, 0
    for i in range(max(1, int(max_attempts or 10))):
        try:
            body = gsql_gen._run(question, history)
        except ValueError as exc:
            history.append(f"{i}: Error: {exc}\n")
            attempts.append({"error": str(exc)[:500]})
            continue
        if body in seen:
            attempts.append({"query": body, "outcome": "repeated an earlier query; stopped"})
            break
        seen.add(body)
        errors = check_gsql(conn, body)
        if errors:
            message = "\n".join(errors)
            history.append(f"{i}: {body}\n\tError: {message}\n")
            attempts.append({"query": body, "error": message[:500], "outcome": "failed check"})
            continue
        try:
            result = run_gsql(conn, body)
        except Exception as exc:
            error = _body_lines(str(exc))
            message = "\n".join([error] + run_error_hints_gsql(error, body))
            history.append(f"{i}: {body}\n\tError: {message}\n")
            attempts.append({"query": body, "error": message[:500]})
            same_run_errors = same_run_errors + 1 if error == last_run_error else 1
            last_run_error = error
            if same_run_errors >= SAME_RUN_ERROR_LIMIT:
                attempts[-1]["outcome"] = f"same run error {same_run_errors} times in a row; stopped"
                break
            continue
        if is_empty_result(result):
            attempts.append({"query": body, "outcome": "no rows"})
            return body, None
        return body, result
    return None, None


class GenerateGSQL(BaseTool):
    """GenerateGSQL Tool.
    Tool to generate and execute the appropriate GSQL query for the question.
    """
    name: str = "GenerateGSQL"
    description: str = "Generates a GSQL query for the question."
    conn: TigerGraphConnectionProxy = None
    llm: LLM = None
    schema_rep: str = None
    schema_ver: int = 0

    def __init__(self, conn: TigerGraphConnectionProxy, llm):
        """Initialize GenerateGSQL.
        Args:
            conn (TigerGraphConnection):
                pyTigerGraph TigerGraphConnection connection to the appropriate database/graph with correct permissions
            llm (LLM_Model):
                LLM_Model class to interact with an external LLM API.
            prompt (str):
                prompt to use with the LLM_Model. Varies depending on LLM service.
        """
        super().__init__()
        self.conn = conn
        self.llm = llm
        self.schema_rep = ""
        self.schema_ver = 0
    
    def _generate_schema_rep(self):
        # Rendered fresh on every call, so description changes apply at once.
        snap = render_schema_rep(self.conn)
        self.schema_rep = snap.schema_rep
        if snap.schema_version is not None:
            self.schema_ver = snap.schema_version
        return self.schema_rep

    def generate_gsql(self, question: str, history: Iterable[str]) -> str:
        """Generate GSQL query for the question.
        Args:
            question (str):
                question to generate the GSQL query for.
            history (Iterable[str]):
                conversation history for context.
        Returns:
            str:
                The statements inside the query's braces, with no header:
                see ``tools.gsql_text`` for the header added around them.
        """
        PROMPT = PromptTemplate(
            template=self.llm.generate_gsql_prompt,
            input_variables=[
                "question",
                "schema",
                "history"
            ],
            partial_variables={
                # Pre-bind the Query Guidance partial; empty when no
                # override is configured.
                "query_guidance": self.llm.query_guidance_block,
            },
        )

        LogWriter.info(f"request_id={req_id_cv.get()} ENTRY generate_gsql with {question}")
        schema = self._generate_schema_rep()

        logger.debug_pii("Prompt to LLM:\n" + PROMPT.invoke({"question": question, "schema": schema, "history": history}).to_string())

        out = self.llm.invoke_with_parser(
            PROMPT, StrOutputParser(),
            {"question": question, "schema": schema, "history": history},
            caller_name="generate_gsql",
        )
        body = query_body(out)

        # Validate the LLM output looks like a GSQL query body
        if not re.search(r"\b(SELECT|PRINT)\b", body, re.I):
            LogWriter.info(f"request_id={req_id_cv.get()} EXIT generate_gsql - LLM did not produce a valid GSQL query")
            raise ValueError(f"LLM did not produce a valid GSQL query: {body[:200]}")

        LogWriter.info(f"request_id={req_id_cv.get()} EXIT generate_gsql with:\n{body}")
        return body

    def _run(self, question: str, history: Iterable[str]):
        """Run the GenerateGSQL tool.
        Args:
            question (str):
                question to generate the GSQL query for.
            history (Iterable[str]):
                conversation history for context.
        Returns:
            str:
                GSQL query for the question.
        """
        return self.generate_gsql(question, history)

    def _arun(self, question: str, history: Iterable[str]):
        raise NotImplementedError("Asynchronous execution is not supported for this tool.") 