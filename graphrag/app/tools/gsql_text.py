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

"""The header of a generated GSQL query, built around the body the model
wrote. The model never writes a header: the same body runs as an
interpreted query and can be saved and installed as a named query."""

import re

_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
# The body starts on this line of a wrapped query; TigerGraph reports error
# lines counted from the header.
BODY_FIRST_LINE = 2
DEFAULT_QUERY_NAME = "answer_question"


def _identifier(kind: str, value: str) -> str:
    text = str(value or "")
    if not _IDENTIFIER.fullmatch(text):
        raise ValueError(f"the {kind} name must start with a letter and hold only letters, "
                         "digits and underscores")
    return text


def wrap_interpreted(graph: str, body: str) -> str:
    """``body`` as an interpreted query on ``graph``."""
    return (f"INTERPRET QUERY () FOR GRAPH {_identifier('graph', graph)} {{\n"
            f"{(body or '').strip()}\n}}")


def wrap_created(graph: str, name: str, body: str) -> str:
    """``body`` as a CREATE QUERY statement that can be saved and installed."""
    return (f"CREATE QUERY {_identifier('query', name)}() FOR GRAPH "
            f"{_identifier('graph', graph)} {{\n{(body or '').strip()}\n}}")


def body_line(line) -> int:
    """A line number TigerGraph reported for a wrapped query, as a line of
    the body; 0 when the line is the header or not a number."""
    return line - BODY_FIRST_LINE + 1 if isinstance(line, int) and line >= BODY_FIRST_LINE else 0
