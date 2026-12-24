"""Drop log output (stack traces, timestamped lines) from long text.

A comment that pastes a log dump fills many chunks with lines no question
is answered from. Only text longer than one chunk is changed, so short
comments stay exactly as written.
"""

from __future__ import annotations

import re

_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_LOG_LINE_RE = re.compile(
    r"""(?ix)
    ^\s*(?:
        \[?\d{4}[-/]\d{2}[-/]\d{2}[T\s]\d{2}:\d{2}:\d{2}
        |\[?(?:TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\]?\b
        |(?:Traceback\s+\(most\s+recent\s+call\s+last\)|Caused\s+by:)
        |(?:at\s+[\w.$]+\([^)]*(?::\d+)?\))
        |(?:File\s+"[^"]+",\s+line\s+\d+)
        |\{.*"(?:timestamp|time|level|severity|logger)"\s*:
    )
    """
)
LOG_OMISSION = "[Log output omitted from search content.]"


def is_log_heavy(lines: list[str]) -> bool:
    non_empty = [line for line in lines if line.strip()]
    if len(non_empty) < 5:
        return False
    matched = sum(bool(_LOG_LINE_RE.search(line)) for line in non_empty)
    return matched >= 3 and matched / len(non_empty) >= 0.6


def strip_log_output(text: str, limit: int) -> str:
    """The text without log-dominated blocks, when it is longer than
    ``limit`` characters (0: never)."""
    if limit <= 0 or len(text) <= limit:
        return text

    def replace_fence(match: re.Match[str]) -> str:
        return LOG_OMISSION if is_log_heavy(match.group(1).splitlines()) else match.group(0)

    filtered = _FENCED_BLOCK_RE.sub(replace_fence, text)
    lines = filtered.splitlines()
    output: list[str] = []
    index = 0
    while index < len(lines):
        end = index
        while end < len(lines) and (not lines[end].strip() or _LOG_LINE_RE.search(lines[end])):
            end += 1
        block = lines[index:end]
        if is_log_heavy(block):
            if not output or output[-1] != LOG_OMISSION:
                output.append(LOG_OMISSION)
            index = end
            continue
        output.append(lines[index])
        index += 1
    return "\n".join(output).strip()
